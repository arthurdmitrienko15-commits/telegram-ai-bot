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
        if NB_ON and t.startswith("/") and t.split()[0].split("@")[0] not in ("/start", "/tetrad", "/notebook", "/last", "/setreka"):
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
# Форма «ő» (он/она) = сам ключ.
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

# Будущее время: fog + инфинитив
FOG = {"ő": "fog", "én": "fogok", "te": "fogsz", "ők": "fognak"}

# Прошедшее время для «ты» (te): вопрос «Ты работал?» -> dolgoztál?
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

# Шаги, которые подаются как вопрос (со знаком «?» в подсказке)
QUESTION_KEYS = {"te", "past_te", "f_te"}

# Допустимые разговорные варианты формы «te»
ALT_TE = {"lakik": ["lakol"], "gondolkodik": ["gondolkodol"]}

# Определённое спряжение (én, te) — для вопроса «Какой ты ищешь?» -> melyiket keresed?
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

# Вопросительные слова, которые осмысленно сочетаются с глаголом:
#   mit = что, hol = где, kit = кого, melyik = какой, hova = куда
WH = {
    "csinál": ["mit", "melyik"],
    "olvas": ["mit", "hol", "melyik"],
    "ír": ["mit", "hol", "melyik"],
    "eszik": ["mit", "hol", "melyik"],
    "iszik": ["mit", "hol", "melyik"],
    "lát": ["mit", "kit", "melyik"],
    "hall": ["mit", "kit", "melyik"],
    "vesz": ["mit", "hol", "melyik"],
    "kér": ["mit", "melyik"],
    "tanul": ["mit", "hol", "melyik"],
    "dolgozik": ["hol"],
    "lakik": ["hol"],
    "beszél": ["hol"],
    "tud": ["mit", "melyik"],
    "akar": ["mit", "kit", "melyik"],
    "megy": ["hova"],
    "jön": ["hova"],
    "alszik": ["hol"],
    "főz": ["mit", "hol", "melyik"],
    "szeret": ["mit", "kit", "melyik"],
    "ad": ["mit", "melyik"],
    "kap": ["mit", "melyik"],
    "fut": ["hol", "hova"],
    "nyit": ["mit", "melyik"],
    "vár": ["mit", "kit", "hol"],
    "keres": ["mit", "hol", "kit", "melyik"],
    "játszik": ["mit", "hol"],
    "fizet": ["mit", "hol", "melyik"],
    "segít": ["hol"],
    "tesz": ["mit", "melyik"],
    "gondolkodik": ["hol"],
    "gépel": ["mit", "hol"],
    "rajzol": ["mit", "hol", "melyik"],
}

# Венгерское слово в ответе («melyik» требует винительного: melyiket)
WH_HU = {"mit": "mit", "hol": "hol", "kit": "kit", "melyik": "melyiket", "hova": "hova"}

# Вопросительные слова на языках интерфейса (для языков без естественных фраз)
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

# Русские формы для естественных фраз: я, ты, мы, они (настоящее время)
RU_PRES = {
    "csinál": ("делаю", "делаешь", "делаем", "делают"),
    "olvas": ("читаю", "читаешь", "читаем", "читают"),
    "ír": ("пишу", "пишешь", "пишем", "пишут"),
    "eszik": ("ем", "ешь", "едим", "едят"),
    "iszik": ("пью", "пьёшь", "пьём", "пьют"),
    "lát": ("вижу", "видишь", "видим", "видят"),
    "hall": ("слышу", "слышишь", "слышим", "слышат"),
    "vesz": ("покупаю", "покупаешь", "покупаем", "покупают"),
    "kér": ("прошу", "просишь", "просим", "просят"),
    "tanul": ("учу", "учишь", "учим", "учат"),
    "dolgozik": ("работаю", "работаешь", "работаем", "работают"),
    "lakik": ("живу", "живёшь", "живём", "живут"),
    "beszél": ("говорю", "говоришь", "говорим", "говорят"),
    "tud": ("знаю", "знаешь", "знаем", "знают"),
    "akar": ("хочу", "хочешь", "хотим", "хотят"),
    "megy": ("иду", "идёшь", "идём", "идут"),
    "jön": ("прихожу", "приходишь", "приходим", "приходят"),
    "alszik": ("сплю", "спишь", "спим", "спят"),
    "főz": ("готовлю", "готовишь", "готовим", "готовят"),
    "szeret": ("люблю", "любишь", "любим", "любят"),
    "ad": ("даю", "даёшь", "даём", "дают"),
    "kap": ("получаю", "получаешь", "получаем", "получают"),
    "fut": ("бегу", "бежишь", "бежим", "бегут"),
    "nyit": ("открываю", "открываешь", "открываем", "открывают"),
    "vár": ("жду", "ждёшь", "ждём", "ждут"),
    "keres": ("ищу", "ищешь", "ищем", "ищут"),
    "játszik": ("играю", "играешь", "играем", "играют"),
    "fizet": ("плачу", "платишь", "платим", "платят"),
    "segít": ("помогаю", "помогаешь", "помогаем", "помогают"),
    "tesz": ("кладу", "кладёшь", "кладём", "кладут"),
    "gondolkodik": ("думаю", "думаешь", "думаем", "думают"),
    "gépel": ("печатаю", "печатаешь", "печатаем", "печатают"),
    "rajzol": ("рисую", "рисуешь", "рисуем", "рисуют"),
}

# Русское прошедшее время (род не важен — пишем «(а)»)
RU_PAST = {
    "csinál": "делал(а)", "olvas": "читал(а)", "ír": "писал(а)",
    "eszik": "ел(а)", "iszik": "пил(а)", "lát": "видел(а)",
    "hall": "слышал(а)", "vesz": "покупал(а)", "kér": "просил(а)",
    "tanul": "учил(а)", "dolgozik": "работал(а)", "lakik": "жил(а)",
    "beszél": "говорил(а)", "tud": "знал(а)", "akar": "хотел(а)",
    "megy": "шёл(шла)", "jön": "приходил(а)", "alszik": "спал(а)",
    "főz": "готовил(а)", "szeret": "любил(а)", "ad": "давал(а)",
    "kap": "получал(а)", "fut": "бежал(а)", "nyit": "открывал(а)",
    "vár": "ждал(а)", "keres": "искал(а)", "játszik": "играл(а)",
    "fizet": "платил(а)", "segít": "помогал(а)", "tesz": "клал(а)",
    "gondolkodik": "думал(а)", "gépel": "печатал(а)", "rajzol": "рисовал(а)",
}

# Английское прошедшее время (he/she ...)
EN_PAST = {
    "csinál": "did", "olvas": "read", "ír": "wrote", "eszik": "ate",
    "iszik": "drank", "lát": "saw", "hall": "heard", "vesz": "bought",
    "kér": "asked for", "tanul": "learned", "dolgozik": "worked",
    "lakik": "lived", "beszél": "spoke", "tud": "knew", "akar": "wanted",
    "megy": "went", "jön": "came", "alszik": "slept", "főz": "cooked",
    "szeret": "loved", "ad": "gave", "kap": "got", "fut": "ran",
    "nyit": "opened", "vár": "waited", "keres": "looked for",
    "játszik": "played", "fizet": "paid", "segít": "helped", "tesz": "put",
    "gondolkodik": "thought", "gépel": "typed", "rajzol": "drew",
}

_RU_PRON = {"én": "я", "te": "ты", "mi": "мы", "ők": "они"}
_RU_BUDU = {
    "én": "я буду", "te": "ты будешь", "ő": "он / она будет",
    "mi": "мы будем", "ők": "они будут",
}
_PRES_IDX = {"én": 0, "te": 1, "mi": 2, "ők": 3}
_EN_PRON = {"én": "I", "te": "you", "mi": "we", "ők": "they"}


def _cap(s):
    return s[:1].upper() + s[1:]


def ru_natural(key, hu, ru, en, l_data):
    """Естественная русская фраза: «Я буду работать», «Ты работал(а)?» ..."""
    if key.startswith("wh_"):  # «Что ты ищешь?», «Где я работаю?» ...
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
    else:  # f_ő, f_én, f_te, f_ők
        s = f"{_RU_BUDU[key[2:]]} {ru}"
    if is_question(key):
        s += "?"
    return _cap(s)


def en_natural(key, hu, ru, en, l_data):
    """Естественная английская фраза: «I will work», «Did you work?» ..."""
    bare = en[3:] if en.startswith("to ") else en
    if key.startswith("wh_"):  # «What do you look for?», «Where do I work?» ...
        _, w, p = key.split("_")
        pron = "you" if p == "te" else "I"
        if w == "hova":
            s = f"where do {pron} {bare} to"
        else:
            s = f"{WH_LABELS['en'][w]} do {pron} {bare}"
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
    else:  # f_ő, f_én, f_te, f_ők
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


# Языки, где вопросы пишутся естественной фразой
NATURAL = {"ru": ru_natural, "en": en_natural}


def hint_for(key, hu, inf):
    """Подсказка под спойлером; у вопросов («ты ...?») добавляем «?»."""
    a = answers_for(key, hu, inf)[0]
    if is_question(key) and not a.endswith("?"):
        a += "?"
    return a

# Вопрос «Что ты ...?» — только для глаголов, у которых есть объект
STEP3_ANSWERS = {
    "csinál": "mit csinálsz?",
    "olvas": "mit olvasol?",
    "ír": "mit írsz?",
    "eszik": "mit eszel?",
    "iszik": "mit iszol?",
    "lát": "mit látsz?",
    "hall": "mit hallasz?",
    "vesz": "mit veszel?",
}

ORDER = ["csinál", "olvas", "ír", "eszik", "iszik", "lát", "hall", "vesz"]


def L(forms, phrases):
    return dict(zip(ORDER, forms)), dict(zip(ORDER, phrases))


_ru_forms, _ru_phr = L(
    ["делает", "читает", "пишет", "ест", "пьёт", "видит", "слышит", "покупает"],
    ["Что ты делаешь?", "Что ты читаешь?", "Что ты пишешь?", "Что ты ешь?",
     "Что ты пьёшь?", "Что ты видишь?", "Что ты слышишь?", "Что ты покупаешь?"],
)
_ru_forms.update({
    "kér": "просит", "tanul": "учит", "dolgozik": "работает", "lakik": "живёт",
    "beszél": "говорит", "tud": "знает / умеет", "akar": "хочет",
    "megy": "идёт / едет", "jön": "приходит", "alszik": "спит",
    "főz": "готовит", "szeret": "любит", "ad": "даёт", "kap": "получает",
    "fut": "бежит", "nyit": "открывает", "vár": "ждёт", "keres": "ищет",
    "játszik": "играет", "fizet": "платит", "segít": "помогает",
    "tesz": "кладёт / ставит",
    "gondolkodik": "думает", "gépel": "печатает", "rajzol": "рисует",
})
_uk_forms, _uk_phr = L(
    ["робить", "читає", "пише", "їсть", "п'є", "бачить", "чує", "купує"],
    ["Що ти робиш?", "Що ти читаєш?", "Що ти пишеш?", "Що ти їси?",
     "Що ти п'єш?", "Що ти бачиш?", "Що ти чуєш?", "Що ти купуєш?"],
)
_uk_forms.update({
    "kér": "просить", "tanul": "вчить", "dolgozik": "працює", "lakik": "живе",
    "beszél": "говорить", "tud": "знає / вміє", "akar": "хоче",
    "megy": "йде / їде", "jön": "приходить", "alszik": "спить",
    "főz": "готує", "szeret": "любить", "ad": "дає", "kap": "отримує",
    "fut": "біжить", "nyit": "відкриває", "vár": "чекає", "keres": "шукає",
    "játszik": "грає", "fizet": "платить", "segít": "допомагає",
    "tesz": "кладе / ставить",
    "gondolkodik": "думає", "gépel": "друкує", "rajzol": "малює",
})
_en_forms, _en_phr = L(
    ["does", "reads", "writes", "eats", "drinks", "sees", "hears", "buys"],
    ["What are you doing?", "What are you reading?", "What are you writing?",
     "What are you eating?", "What are you drinking?", "What do you see?",
     "What do you hear?", "What are you buying?"],
)
_en_forms.update({
    "kér": "asks for", "tanul": "learns", "dolgozik": "works", "lakik": "lives",
    "beszél": "speaks", "tud": "knows", "akar": "wants", "megy": "goes",
    "jön": "comes", "alszik": "sleeps", "főz": "cooks", "szeret": "loves",
    "ad": "gives", "kap": "gets", "fut": "runs", "nyit": "opens",
    "vár": "waits", "keres": "looks for", "játszik": "plays", "fizet": "pays",
    "segít": "helps", "tesz": "puts",
    "gondolkodik": "thinks", "gépel": "types", "rajzol": "draws",
})
_es_forms, _es_phr = L(
    ["hace", "lee", "escribe", "come", "bebe", "ve", "oye", "compra"],
    ["¿Qué haces?", "¿Qué lees?", "¿Qué escribes?", "¿Qué comes?",
     "¿Qué bebes?", "¿Qué ves?", "¿Qué oyes?", "¿Qué compras?"],
)
_fr_forms, _fr_phr = L(
    ["fait", "lit", "écrit", "mange", "boit", "voit", "entend", "achète"],
    ["Qu'est-ce que tu fais ?", "Qu'est-ce que tu lis ?",
     "Qu'est-ce que tu écris ?", "Qu'est-ce que tu manges ?",
     "Qu'est-ce que tu bois ?", "Qu'est-ce que tu vois ?",
     "Qu'est-ce que tu entends ?", "Qu'est-ce que tu achètes ?"],
)
_de_forms, _de_phr = L(
    ["macht", "liest", "schreibt", "isst", "trinkt", "sieht", "hört", "kauft"],
    ["Was machst du?", "Was liest du?", "Was schreibst du?", "Was isst du?",
     "Was trinkst du?", "Was siehst du?", "Was hörst du?", "Was kaufst du?"],
)
_it_forms, _it_phr = L(
    ["fa", "legge", "scrive", "mangia", "beve", "vede", "sente", "compra"],
    ["Cosa fai?", "Cosa leggi?", "Cosa scrivi?", "Cosa mangi?", "Cosa bevi?",
     "Cosa vedi?", "Cosa senti?", "Cosa compri?"],
)
_pl_forms, _pl_phr = L(
    ["robi", "czyta", "pisze", "je", "pije", "widzi", "słyszy", "kupuje"],
    ["Co robisz?", "Co czytasz?", "Co piszesz?", "Co jesz?", "Co pijesz?",
     "Co widzisz?", "Co słyszysz?", "Co kupujesz?"],
)
_zh_forms, _zh_phr = L(
    ["做", "读", "写", "吃", "喝", "看见", "听见", "买"],
    ["你在做什么？", "你在读什么？", "你在写什么？", "你在吃什么？",
     "你在喝什么？", "你看到了什么？", "你听到了什么？", "你在买什么？"],
)
_pt_forms, _pt_phr = L(
    ["faz", "lê", "escreve", "come", "bebe", "vê", "ouve", "compra"],
    ["O que você está fazendo?", "O que você está lendo?",
     "O que você está escrevendo?", "O que você está comendo?",
     "O que você está bebendo?", "O que você vê?", "O que você ouve?",
     "O que você está comprando?"],
)

# pron: я, ты, он/она, мы, они — для вопросов вида «я + глагол»
LANGUAGES = {
    "ru": {
        "name": "🇷🇺 Русский",
        "welcome": "Отлично! Выбери глагол для тренировки с помощью кнопок внизу:",
        "choose_btn": "Пожалуйста, выбери глагол с помощью кнопок:",
        "correct": "Правильно! 🎉",
        "fire": "Отлично! 🔥",
        "finish": "🎉 Молодчина! Глагол пройден полностью! Выбери новый:",
        "retry": "Не совсем так. Попробуй ещё раз для глагола «{v}»:",
        "step": "Шаг {n}/{t}: ",
        "q1": "Как будет «{v}» по-венгерски?",
        "q2": "Как будет «он / она {f}»?",
        "q3": "Как будет «{p}»?",
        "qg": "Как будет: {who} + «{v}»?",
        "qn": "Как будет «{s}»?",
        "pron": {"én": "я", "te": "ты", "ő": "он / она", "mi": "мы", "ők": "они"},
        "past": "прошедшее",
        "future": "будущее",
        "forms": _ru_forms,
        "phrases": _ru_phr,
        "morning": "☀️ Доброе утро! Время повторить венгерские глаголы?",
        "day": "☕️ Как проходит день? Давай разомнёмся и повторим пару глаголов!",
        "evening": "🌙 Вечернее повторение! Не забудь закрепить глаголы перед сном.",
    },
    "en": {
        "name": "🇬🇧 English",
        "welcome": "Great! Choose a verb to practice using the buttons below:",
        "choose_btn": "Please choose a verb using the buttons:",
        "correct": "Correct! 🎉",
        "fire": "Great! 🔥",
        "finish": "🎉 Awesome! Verb completed! Choose a new one:",
        "retry": "Not quite. Try again for «{v}»:",
        "step": "Step {n}/{t}: ",
        "q1": "How do you say «{v}» in Hungarian?",
        "q2": "How do you say 'he/she {f}'?",
        "q3": "How do you say «{p}»?",
        "qg": "How do you say: {who} + «{v}»?",
        "qn": "How do you say «{s}»?",
        "pron": {"én": "I", "te": "you", "ő": "he / she", "mi": "we", "ők": "they"},
        "past": "past",
        "future": "future",
        "forms": _en_forms,
        "phrases": _en_phr,
        "morning": "☀️ Good morning! Time to practice Hungarian verbs?",
        "day": "☕️ How is your day going? Let's practice a few verbs!",
        "evening": "🌙 Evening review! Don't forget to practice before sleep.",
    },
    "es": {
        "name": "🇪🇸 Español",
        "welcome": "¡Genial! Elige un verbo para practicar usando los botones de abajo:",
        "choose_btn": "Por favor, elige un verbo usando los botones:",
        "correct": "¡Correcto! 🎉",
        "fire": "¡Excelente! 🔥",
        "finish": "🎉 ¡Increíble! ¡Verbo completado! Elige uno nuevo:",
        "retry": "No exactamente. Inténtalo de nuevo para «{v}»:",
        "step": "Paso {n}/{t}: ",
        "q1": "¿Cómo se dice «{v}» en húngaro?",
        "q2": "¿Cómo se dice «él/ella {f}»?",
        "q3": "¿Cómo se dice «{p}»?",
        "qg": "¿Cómo se dice: {who} + «{v}»?",
        "pron": {"én": "yo", "te": "tú", "ő": "él / ella", "mi": "nosotros", "ők": "ellos"},
        "past": "pasado",
        "future": "futuro",
        "forms": _es_forms,
        "phrases": _es_phr,
        "morning": "☀️ ¡Buenos días! ¿Hora de repasar verbos?",
        "day": "☕️ ¿Cómo va el día? ¡Vamos a practicar unos verbos!",
        "evening": "🌙 ¡Repaso nocturno! No olvides practicar antes de dormir.",
    },
    "fr": {
        "name": "🇫🇷 Français",
        "welcome": "Super ! Choisissez un verbe à pratiquer en utilisant les boutons ci-dessous :",
        "choose_btn": "Veuillez choisir un verbe en utilisant les boutons :",
        "correct": "Correct ! 🎉",
        "fire": "Excellent ! 🔥",
        "finish": "🎉 Bravo ! Verbe terminé ! Choisissez-en un nouveau :",
        "retry": "Pas tout à fait. Réessayez pour «{v}» :",
        "step": "Étape {n}/{t} : ",
        "q1": "Comment dit-on «{v}» en hongrois ?",
        "q2": "Comment dit-on « il/elle {f} » ?",
        "q3": "Comment dit-on « {p} » ?",
        "qg": "Comment dit-on : {who} + «{v}» ?",
        "pron": {"én": "je", "te": "tu", "ő": "il / elle", "mi": "nous", "ők": "ils"},
        "past": "passé",
        "future": "futur",
        "forms": _fr_forms,
        "phrases": _fr_phr,
        "morning": "☀️ Bonjour ! Il est temps de réviser les verbes ?",
        "day": "☕️ Comment se passe ta journée ? Pratiquons quelques verbes !",
        "evening": "🌙 Révision du soir ! N'oublie pas de réviser avant de dormir.",
    },
    "de": {
        "name": "🇩🇪 Deutsch",
        "welcome": "Super! Wähle ein Verb zum Üben mit den Buttons unten:",
        "choose_btn": "Bitte wähle ein Verb über die Buttons:",
        "correct": "Richtig! 🎉",
        "fire": "Super! 🔥",
        "finish": "🎉 Geschafft! Verb abgeschlossen! Wähle ein neues:",
        "retry": "Nicht ganz. Versuche es noch einmal für «{v}»:",
        "step": "Schritt {n}/{t}: ",
        "q1": "Wie sagt man «{v}» auf Ungarisch?",
        "q2": "Wie sagt man „er/sie {f}“?",
        "q3": "Wie sagt man „{p}“?",
        "qg": "Wie sagt man: {who} + «{v}»?",
        "pron": {"én": "ich", "te": "du", "ő": "er / sie", "mi": "wir", "ők": "sie (Plural)"},
        "past": "Vergangenheit",
        "future": "Zukunft",
        "forms": _de_forms,
        "phrases": _de_phr,
        "morning": "☀️ Guten Morgen! Zeit, Verben zu üben?",
        "day": "☕️ Wie läuft dein Tag? Lass uns ein paar Verben üben!",
        "evening": "🌙 Abendliche Wiederholung! Vergiss nicht, vor dem Schlafen zu üben.",
    },
    "it": {
        "name": "🇮🇹 Italiano",
        "welcome": "Ottimo! Scegli un verbo da praticare usando i pulsanti in basso:",
        "choose_btn": "Per favore, scegli un verbo usando i pulsanti:",
        "correct": "Corretto! 🎉",
        "fire": "Ottimo! 🔥",
        "finish": "🎉 Ottimo lavoro! Verbo completato! Scegline uno nuovo:",
        "retry": "Non proprio. Riprova per «{v}»:",
        "step": "Passo {n}/{t}: ",
        "q1": "Come si dice «{v}» in ungherese?",
        "q2": "Come si dice «lui/lei {f}»?",
        "q3": "Come si dice «{p}»?",
        "qg": "Come si dice: {who} + «{v}»?",
        "pron": {"én": "io", "te": "tu", "ő": "lui / lei", "mi": "noi", "ők": "loro"},
        "past": "passato",
        "future": "futuro",
        "forms": _it_forms,
        "phrases": _it_phr,
        "morning": "☀️ Buongiorno! È ora di ripassare i verbi?",
        "day": "☕️ Come va la giornata? Facciamo un po' di pratica!",
        "evening": "🌙 Ripasso serale! Non dimenticare di ripassare prima di dormire.",
    },
    "pl": {
        "name": "🇵🇱 Polski",
        "welcome": "Świetnie! Wybierz czasownik do ćwiczeń za pomocą przycisków:",
        "choose_btn": "Proszę wybrać czasownik za pomocą przycisków:",
        "correct": "Dobrze! 🎉",
        "fire": "Świetnie! 🔥",
        "finish": "🎉 Super! Czasownik zaliczony! Wybierz nowy:",
        "retry": "Nie do końca. Spróbuj ponownie dla «{v}»:",
        "step": "Krok {n}/{t}: ",
        "q1": "Jak będzie «{v}» po węgiersku?",
        "q2": "Jak będzie „on/ona {f}”?",
        "q3": "Jak będzie „{p}”?",
        "qg": "Jak będzie: {who} + «{v}»?",
        "pron": {"én": "ja", "te": "ty", "ő": "on / ona", "mi": "my", "ők": "oni"},
        "past": "przeszłość",
        "future": "przyszłość",
        "forms": _pl_forms,
        "phrases": _pl_phr,
        "morning": "☀️ Dzień dobry! Czas powtórzyć czasowniki?",
        "day": "☕️ Jak mija dzień? Przećwiczmy kilka czasowników!",
        "evening": "🌙 Wieczorna powtórka! Nie zapomnij poćwiczyć przed snem.",
    },
    "uk": {
        "name": "🇺🇦 Українська",
        "welcome": "Чудово! Вибери дієслово для тренування за допомогою кнопок внизу:",
        "choose_btn": "Будь ласка, вибери дієслово за допомогою кнопок:",
        "correct": "Правильно! 🎉",
        "fire": "Чудово! 🔥",
        "finish": "🎉 Молодчина! Дієслово пройдено повністю! Вибери нове:",
        "retry": "Не зовсім так. Спробуй ще раз для дієслова «{v}»:",
        "step": "Крок {n}/{t}: ",
        "q1": "Як буде «{v}» угорською?",
        "q2": "Як буде «він / вона {f}»?",
        "q3": "Як буде «{p}»?",
        "qg": "Як буде: {who} + «{v}»?",
        "pron": {"én": "я", "te": "ти", "ő": "він / вона", "mi": "ми", "ők": "вони"},
        "past": "минуле",
        "future": "майбутнє",
        "forms": _uk_forms,
        "phrases": _uk_phr,
        "morning": "☀️ Доброго ранку! Час повторити угорські дієслова?",
        "day": "☕️ Як проходить день? Давай розімнемося і повторимо пару дієслів!",
        "evening": "🌙 Вечірнє повторення! Не забудь закріпити дієслова перед сном.",
    },
    "zh": {
        "name": "🇨🇳 中文",
        "welcome": "太好了！请使用下方的按钮选择要练习的动词：",
        "choose_btn": "请使用按钮选择动词：",
        "correct": "正确！🎉",
        "fire": "太棒了！🔥",
        "finish": "🎉 太棒了！这个动词已全部完成！请选择新动词：",
        "retry": "不太对。请再试一次「{v}」：",
        "step": "第{n}/{t}步：",
        "q1": "「{v}」用匈牙利语怎么说？",
        "q2": "“他/她{f}”用匈牙利语怎么说？",
        "q3": "“{p}”用匈牙利语怎么说？",
        "qg": "用匈牙利语怎么说：{who} + 「{v}」？",
        "pron": {"én": "我", "te": "你", "ő": "他 / 她", "mi": "我们", "ők": "他们"},
        "past": "过去",
        "future": "将来",
        "forms": _zh_forms,
        "phrases": _zh_phr,
        "morning": "☀️ 早上好！是时候练习匈牙利语动词了吗？",
        "day": "☕️ 今天过得怎么样？让我们练习几个动词吧！",
        "evening": "🌙 晚间复习！睡觉前别忘了复习动词。",
    },
    "pt": {
        "name": "🇵🇹 Português",
        "welcome": "Ótimo! Escolha um verbo para praticar usando os botões abaixo:",
        "choose_btn": "Por favor, escolha um verbo usando os botões:",
        "correct": "Correto! 🎉",
        "fire": "Excelente! 🔥",
        "finish": "🎉 Parabéns! Verbo concluído! Escolha um novo:",
        "retry": "Não exatamente. Tente novamente para «{v}»:",
        "step": "Passo {n}/{t}: ",
        "q1": "Como se diz «{v}» em húngaro?",
        "q2": "Como se diz «ele/ela {f}»?",
        "q3": "Como se diz «{p}»?",
        "qg": "Como se diz: {who} + «{v}»?",
        "pron": {"én": "eu", "te": "você", "ő": "ele / ela", "mi": "nós", "ők": "eles"},
        "past": "passado",
        "future": "futuro",
        "forms": _pt_forms,
        "phrases": _pt_phr,
        "morning": "☀️ Bom dia! Hora de praticar os verbos húngaros?",
        "day": "☕️ Como está sendo o seu dia? Vamos praticar alguns verbos!",
        "evening": "🌙 Revisão da noite! Não se esqueça de praticar antes de dormir.",
    },
}


# ---------------------------------------------------------------- helpers

# --- Каомодзи вместо обычных эмодзи (случайный из набора каждый раз) ---
KAO_HAPPY = [  # «Правильно!»
    "ʕ•ᴥ•ʔ", "(≧◡≦)", "(๑>ᴗ<๑)", "(o˘◡˘o)", "(｡•ㅅ•｡)♡",
    "( ´ ω ` )♡", "(づᴗ_ᴗ)づ♡", "(=^･ω･^=)", "ʕっ•ᴥ•ʔっ", "ฅ^•ﻌ•^ฅ",
]
KAO_GREAT = [  # «Отлично!»
    "ʕ≧ᴥ≦ʔ", "(>ᴗ<)", "(=`ω´=)", "(≧◡≦)♡", "ʕっ•ᴥ•ʔっ", "(๑>ᴗ<๑)",
]
KAO_DONE = [  # глагол пройден полностью
    "ʕっ•ᴥ•ʔっ♡", "(づᴗ_ᴗ)づ♡", "(๑>ᴗ<๑)♡", "ʕ≧ᴥ≦ʔ♡",
]
KAO_SAD = [  # неправильный ответ
    "ʕ´•ᴥ•`ʔ", "(´･ω･`)", "(´• ω •`)",
]
KAO_TIME = {  # напоминания
    "morning": ["(≧◡≦)♡", "ʕ•ᴥ•ʔ", "(o˘◡˘o)"],
    "day": ["(=^･ω･^=)", "ฅ^•ﻌ•^ฅ", "(｡•ㅅ•｡)♡"],
    "evening": ["(˘ω˘)zzZ", "ʕ-ᴥ-ʔ♡", "( ´ ω ` )♡"],
}
K_LANG = "(=^･ω･^=)"
CARDS_BTN = "Cards (=^･ω･^=)"  # кнопка запуска игры с картинками

# Убираем обычные эмодзи из текстов (флаги в названиях языков не трогаем)
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿️‍]+")


def _strip_emoji(s):
    return _EMOJI_RE.sub("", s).strip()


for _l in LANGUAGES.values():
    for _k in ("correct", "fire", "finish", "morning", "day", "evening"):
        _l[_k] = _strip_emoji(_l[_k])


def verb_name(lang, ru, en):
    """Как называть глагол в вопросе: по-русски для ru/uk, иначе по-английски."""
    return ru if lang in ("ru", "uk") else en


def norm(text):
    """Нормализация: регистр, акценты, знаки препинания, пробелы."""
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    for ch in "?!.,":
        text = text.replace(ch, "")
    return " ".join(text.split())


# Местоимения (после norm: én→en, ő→o, ők→ok) — их можно писать перед ответом
_PRON_NORM = {"en", "te", "o", "mi", "ti", "ok"}


def strip_pronoun(text):
    parts = text.split(" ", 1)
    if len(parts) == 2 and parts[0] in _PRON_NORM and parts[1]:
        return parts[1]
    return text


def build_steps(hu, l_data):
    steps = ["inf", "ő", "én", "te", "mi", "ők"]
    # вопросы с вопросительным словом: «Что ты ищешь?», «Где я ищу?» ...
    for w in WH.get(hu, []):
        steps += [f"wh_{w}_te", f"wh_{w}_én"]
    steps += [
        "past", "past_te",
        "f_ő", "f_én", "f_te", "f_ők",
    ]
    return steps


def answers_for(key, hu, inf):
    """Список допустимых ответов; первый — тот, что показываем в подсказке."""
    én, te, mi, ők, past = CONJ[hu]
    if key == "inf":
        return [inf]
    if key == "ő":
        return [hu]
    if key.startswith("wh_"):
        _, w, p = key.split("_")
        if w == "melyik":
            form = DEF_CONJ[hu][0 if p == "én" else 1]
            forms = [form]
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
        if key == "past":
            who = f"{pron['ő']} ({l_data['past']})"
        elif key == "past_te":
            who = f"{pron['te']} ({l_data['past']})"
        elif key.startswith("wh_"):
            _, w, p = key.split("_")
            who = f"{WH_LABELS[lang][w]} + {pron[p]}"
        elif key.startswith("f_"):
            who = f"{pron[key[2:]]} ({l_data['future']})"
        else:
            who = pron[key]
        body = l_data["qg"].format(who=who, v=v)
    # если фраза в кавычках уже заканчивается на «?», не дублируем знак после неё
    for dup, fixed in (("?»?", "?»"), ("?“?", "?“"), ("?”?", "?”"), ("? » ?", "? »")):
        body = body.replace(dup, fixed)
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
    """3 случайных глагола для прописей, кроме недавно выученных."""
    pool = [v for v in VERBS_DATABASE if v[0] not in exclude]
    if len(pool) < 3:
        pool = VERBS_DATABASE
    selected = random.sample(pool, 3)
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for hu, ru, en, inf in selected:
        markup.add(KeyboardButton(text=f"{hu} ({verb_name(lang, ru, en)})"))
    markup.add(KeyboardButton(text=exit_label(lang)))
    return markup


def find_verb(text):
    """Ищем глагол по нажатой кнопке «hall (слышать)» или по точному слову."""
    t = text.lower().strip()
    head = t.split(" (")[0].strip()
    for verb in VERBS_DATABASE:
        hu, ru, en, inf = verb
        if head in (hu, inf) or t in (ru.lower(), en.lower()):
            return verb
    return None


def escape_markdown_v2(text):
    text = text.replace("\\", "\\\\")  # сначала сам обратный слеш
    special_chars = "_*[]()~`>#+-=|{}.!"
    for char in special_chars:
        text = text.replace(char, f"\\{char}")
    return text


def send_reply(chat_id, text_main, spoiler_word="", reply_markup=None):
    """Отправляет текст; подсказка (полный ответ) идёт под спойлером."""
    msg = escape_markdown_v2(text_main)
    if spoiler_word:
        msg += f"\n\n||{escape_markdown_v2(spoiler_word)}||"
    try:
        bot.send_message(chat_id=chat_id, text=msg, parse_mode="MarkdownV2", reply_markup=reply_markup)
    except Exception as e:
        print(f"Ошибка MarkdownV2: {e}")
        fallback = text_main
        if spoiler_word:
            fallback += f"\n\n({spoiler_word})"
        bot.send_message(chat_id=chat_id, text=fallback, reply_markup=reply_markup)


def new_state(user_id, lang):
    recent = active_trainings.get(user_id, {}).get("recent", [])
    active_trainings[user_id] = {"lang": lang, "step": 0, "recent": recent}
    save_users()
    return active_trainings[user_id]


# --------------------------------------------------------------- handlers

# ------------------------------------------------------------ карточки

# ------------------------------------------------ маленькие разговоры Réka
# Короткие тёплые фразы между тренировкой и карточками. Зависят от времени
# суток в Будапеште. Для языков без своего списка берём английский.
CHAT_LINES = {
    "ru": {
        "night": [
            "Уже поздно, а ты всё учишь. Горжусь тобой. Спокойной ночи и сладких снов!",
            "Спокойной ночи! Венгерский подождёт до утра, а во сне слова тоже отлично укладываются.",
            "Ночь на дворе. Ещё чуть-чуть и спать, хорошо? Я рядом, когда проснёшься.",
        ],
        "morning": [
            "Доброе утро! Рада тебя видеть. Пара глаголов к кофе?",
            "С добрым утром! Сегодня у нас всё получится.",
        ],
        "day": [
            "Привет! Как день? Давай немного позанимаемся, я никуда не спешу.",
            "Ты молодец, что заглянул. Продолжим?",
        ],
        "evening": [
            "Добрый вечер! Ты хорошо поработал. Ещё немного, и можно отдыхать.",
            "Вечер, самое время для спокойного повторения. Я с тобой.",
        ],
    },
    "en": {
        "night": [
            "It's late and you're still learning. I'm proud of you. Good night and sweet dreams!",
            "Good night! Hungarian can wait until morning, and words settle in nicely while you sleep.",
            "It's night already. Just a little more and then sleep, okay? I'll be here when you wake up.",
        ],
        "morning": [
            "Good morning! So nice to see you. A few verbs with your coffee?",
            "Good morning! Today is going to go well.",
        ],
        "day": [
            "Hi! How is your day? Let's practice a little, I'm in no rush.",
            "I'm glad you came by. Shall we continue?",
        ],
        "evening": [
            "Good evening! You've done well today. A little more and then rest.",
            "Evening is a calm time to review. I'm with you.",
        ],
    },
    "uk": {
        "night": [
            "Вже пізно, а ти все вчиш. Пишаюся тобою. На добраніч і солодких снів!",
            "На добраніч! Угорська зачекає до ранку, а уві сні слова теж добре вкладаються.",
        ],
        "morning": ["Доброго ранку! Радію тебе бачити. Кілька дієслів до кави?"],
        "day": ["Привіт! Як день? Давай трохи позаймаємося, я нікуди не поспішаю."],
        "evening": ["Добрий вечір! Ти добре попрацював. Ще трохи, і можна відпочивати."],
    },
}


def chat_period():
    h = datetime.now(BUDAPEST_TZ).hour
    if h >= 22 or h < 5:
        return "night"
    if h < 11:
        return "morning"
    if h < 18:
        return "day"
    return "evening"


# Réka говорит по-венгерски. Перевод прячется под спойлер.
CHAT_HU = {
    "night": [
        "Már késő van, és te még tanulsz. Büszke vagyok rád! Jó éjszakát, szép álmokat!",
        "Jó éjszakát! A magyar megvár reggelig, a szavak alvás közben is a helyükre kerülnek.",
        "Már éjszaka van. Még egy kicsit, aztán aludj, jó? Itt leszek, amikor felébredsz.",
    ],
    "morning": [
        "Jó reggelt! Örülök, hogy látlak. Néhány ige a kávé mellé?",
        "Jó reggelt! Ma minden sikerülni fog.",
    ],
    "day": [
        "Szia! Hogy telik a napod? Gyakoroljunk egy kicsit, nem sietek sehová.",
        "Örülök, hogy benéztél. Folytatjuk?",
    ],
    "evening": [
        "Jó estét! Ma jól dolgoztál. Még egy kicsit, aztán pihenj.",
        "Az este nyugodt idő az ismétlésre. Veled vagyok.",
    ],
}


def reka_chat(lang):
    """Возвращает (текст, parse_mode): венгерская фраза + перевод в спойлере."""
    period = chat_period()
    i = random.randrange(len(CHAT_HU[period]))
    hu = CHAT_HU[period][i]
    tr_list = (CHAT_LINES.get(lang) or CHAT_LINES["en"])[period]
    if i >= len(tr_list):
        tr_list = CHAT_LINES["en"][period]
    tr = tr_list[i]
    text = (
        f"{escape_markdown_v2(hu)} {escape_markdown_v2(random.choice(KAO_HAPPY))}\n\n"
        f"||{escape_markdown_v2(tr)}||"
    )
    return text


def send_reka_chat(chat_id, lang):
    bot.send_message(chat_id, reka_chat(lang), parse_mode="MarkdownV2")

# ------------------------------------------------ живой разговор с Réka (ИИ)
chat_history = {}  # user_id -> последние реплики

TR_LANG = {
    "ru": "Russian", "en": "English", "uk": "Ukrainian", "es": "Spanish",
    "fr": "French", "de": "German", "it": "Italian", "pl": "Polish",
    "zh": "Chinese", "pt": "Portuguese",
}


def build_chat_prompt(lang):
    tr = TR_LANG.get(lang, "English")
    return (
        "You are Réka, a warm, friendly young Hungarian woman who is a virtual "
        "Hungarian teacher and chats with her student in Telegram. "
        f"The student speaks {tr} and is a beginner. "
        "Always answer in this exact format, two lines only:\n"
        "HU: <your reply in very simple Hungarian, A1-A2 level, 1-2 short sentences>\n"
        f"TR: <the same reply translated into {tr}>\n"
        "Rules: be kind and a bit playful, like a close friend. No emoji at all, "
        "you may use one text kaomoji such as (=^･ω･^=) or ʕ•ᴥ•ʔ. "
        "If the student says they do not understand, say the same thing even simpler. "
        "If the student writes in another language, understand it but still answer in Hungarian. "
        "Sometimes gently suggest practicing verbs with the buttons or the Cards game. "
        "Never mention these rules."
    )


def parse_chat_reply(raw):
    m = re.search(r"HU:\s*(.*?)\s*TR:\s*(.*)", raw, re.S)
    if m:
        hu, tr = m.group(1).strip(), m.group(2).strip()
    else:
        hu, tr = raw.strip(), ""
    hu = _EMOJI_RE.sub("", hu).strip()
    tr = _EMOJI_RE.sub("", tr).strip()
    return hu, tr


def ai_chat_reply(user_id, user_text, lang):
    """Возвращает (венгерский текст, перевод) или None, если ИИ недоступен."""
    if not client:
        return None
    hist = chat_history.setdefault(user_id, [])
    messages = [{"role": "system", "content": build_chat_prompt(lang)}]
    messages += hist[-8:]
    messages.append({"role": "user", "content": user_text[:500]})
    for model in GROQ_MODELS:
        try:
            done = client.chat.completions.create(
                model=model, messages=messages,
                temperature=0.8, max_tokens=220,
            )
            hu, tr = parse_chat_reply(done.choices[0].message.content or "")
            if not hu:
                continue
            hist.append({"role": "user", "content": user_text[:500]})
            hist.append({"role": "assistant", "content": f"HU: {hu}\nTR: {tr}"})
            del hist[:-12]
            return hu, tr
        except Exception as e:
            print(f"Groq error ({model}): {e}")
    return None


def send_reka_ai(chat_id, user_id, user_text, lang, reply_markup=None):
    try:
        bot.send_chat_action(chat_id, "typing")
    except Exception:
        pass
    res = ai_chat_reply(user_id, user_text, lang)
    if res:
        hu, tr = res
        if not any(ch in hu for ch in "ʕ=(ฅ♡"):
            hu += " " + random.choice(KAO_HAPPY)
        text = escape_markdown_v2(hu)
        if tr:
            text += f"\n\n||{escape_markdown_v2(tr)}||"
        plain = hu + (f"\n\n({tr})" if tr else "")
    else:
        try:
            if U(user_id)["setup"] == "ready":      # ИИ нет: любое слово от тебя значит «Дальше», а не болтовню-приветствие
                go_next(user_id, chat_id)
                return
        except Exception as e:
            print(f"Дальше вместо болтовни не вышло: {e}")
        text = reka_chat(lang)  # запасной вариант без ИИ: венгерская фраза + перевод
        plain = re.sub(r"[\\|]", "", text)
    try:
        bot.send_message(chat_id, text, parse_mode="MarkdownV2", reply_markup=reply_markup)
    except Exception as e:
        print(f"Ошибка MarkdownV2: {e}")
        bot.send_message(chat_id, plain, reply_markup=reply_markup)


# ------------------------------------------------ меню карточек и выход
K_EXIT = "(´･ω･`)"
MENU_TXT = {
    "ru": {"main": "Выбери раздел:", "title": "Что тренируем?", "v": "Глаголы", "c": "Цвета", "a": "Всё вместе", "mode": "Режим", "exit": "Выйти"},
    "en": {"main": "Choose a section:", "title": "What shall we practice?", "v": "Verbs", "c": "Colors", "a": "Everything", "mode": "Mode", "exit": "Exit"},
    "uk": {"main": "Обери розділ:", "title": "Що тренуємо?", "v": "Дієслова", "c": "Кольори", "a": "Все разом", "mode": "Режим", "exit": "Вийти"},
    "es": {"main": "Elige una sección:", "title": "¿Qué practicamos?", "v": "Verbos", "c": "Colores", "a": "Todo", "mode": "Modo", "exit": "Salir"},
    "fr": {"main": "Choisis une section :", "title": "Qu'est-ce qu'on s'entraîne ?", "v": "Verbes", "c": "Couleurs", "a": "Tout", "mode": "Mode", "exit": "Quitter"},
    "de": {"main": "Wähle einen Bereich:", "title": "Was üben wir?", "v": "Verben", "c": "Farben", "a": "Alles", "mode": "Modus", "exit": "Beenden"},
    "it": {"main": "Scegli una sezione:", "title": "Cosa esercitiamo?", "v": "Verbi", "c": "Colori", "a": "Tutto", "mode": "Modalità", "exit": "Esci"},
    "pl": {"main": "Wybierz dział:", "title": "Co ćwiczymy?", "v": "Czasowniki", "c": "Kolory", "a": "Wszystko", "mode": "Tryb", "exit": "Wyjdź"},
    "zh": {"main": "请选择板块：", "title": "练习什么？", "v": "动词", "c": "颜色", "a": "全部", "mode": "模式", "exit": "退出"},
    "pt": {"main": "Escolha uma seção:", "title": "O que vamos praticar?", "v": "Verbos", "c": "Cores", "a": "Tudo", "mode": "Modo", "exit": "Sair"},
}
EXIT_BTNS = {f"{m['exit']} {K_EXIT}" for m in MENU_TXT.values()}


def menu_txt(lang):
    return MENU_TXT.get(lang) or MENU_TXT["en"]


def exit_label(lang):
    return f"{menu_txt(lang)['exit']} {K_EXIT}"


def exit_keyboard(lang):
    """Кнопка выхода внизу экрана на время тренировки глагола."""
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    if edge_tts is not None:
        kb.row(KeyboardButton(text=AUDIO_BTN), KeyboardButton(text=exit_label(lang)))
    else:
        kb.add(KeyboardButton(text=exit_label(lang)))
    return kb


K_VERBS = "ʕ•ᴥ•ʔ"
VERBS_BTNS = {f"{m['v']} {K_VERBS}" for m in MENU_TXT.values()}


def verbs_label(lang):
    return f"{menu_txt(lang)['v']} {K_VERBS}"


MODES_NAMES = {
    "ru": "Режимы", "en": "Modes", "uk": "Режими", "es": "Modos", "fr": "Modes",
    "de": "Modi", "it": "Modalità", "pl": "Tryby", "zh": "模式", "pt": "Modos",
}
# в сравнении убираем невидимый знак эмодзи (U+FE0F): Telegram может его потерять
MODES_BTNS = {f"⚙️ {n}".replace("\ufe0f", "") for n in MODES_NAMES.values()}


def modes_label(lang):
    return f"⚙️ {MODES_NAMES.get(lang) or MODES_NAMES['en']}"


def main_keyboard(lang, uid=None):
    """Внизу одна кнопка «➡️ Дальше» (её можно выключить в /settings)."""
    if uid is not None and not U(uid)["next_btn"]:
        return ReplyKeyboardRemove()
    return next_keyboard(lang)


def exit_to_menu(chat_id, user_id):
    """Выход из тренировки или карточек: возвращаем список глаголов."""
    state = active_trainings.get(user_id)
    if not state or state.get("lang") not in LANGUAGES:
        bot.send_message(
            chat_id,
            f"{K_LANG} Выберите язык интерфейса / Choose your language:",
            reply_markup=get_language_keyboard(),
        )
        return
    lang = state["lang"]
    state.pop("verb", None)
    state.pop("steps", None)
    state["step"] = 0
    bot.send_message(
        chat_id,
        f"{random.choice(KAO_DONE)} {main_prompt(lang)}",
        reply_markup=main_keyboard(lang, user_id),
    )


def card_menu_markup(lang):
    m = menu_txt(lang)
    cards = available_cards()
    has_v = any(c.startswith("v:") for c in cards)
    has_c = any(c.startswith("c:") for c in cards)
    mk = InlineKeyboardMarkup(row_width=2)
    row = []
    if has_v:
        row.append(InlineKeyboardButton(text=m["v"], callback_data="cm:v"))
    if has_c:
        row.append(InlineKeyboardButton(text=m["c"], callback_data="cm:c"))
    if row:
        mk.row(*row)
    if has_v and has_c:
        mk.row(InlineKeyboardButton(text=m["a"], callback_data="cm:a"))
    mk.row(InlineKeyboardButton(text=exit_label(lang), callback_data="cq"))
    return mk


def show_card_menu(chat_id, lang):
    bot.send_message(
        chat_id,
        f"{menu_txt(lang)['title']} {random.choice(KAO_HAPPY)}",
        reply_markup=card_menu_markup(lang),
    )


# Папка с картинками лежит рядом с bot.py: bot.py + cards/ad.jpg, cards/fut.jpg ...
CARDS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cards")

# Глагол -> файл с картинкой Réka
CARD_FILES = {
    "ad": "ad.jpg",
    "gondolkodik": "gondolkodik.jpg",
    "fut": "fut.jpg",
    "ír": "ir.jpg",
    "dolgozik": "dolgozik.jpg",
    "rajzol": "rajzol.jpg",
    "tanul": "tanul.jpg",
}

# Глаголы, которые нельзя предлагать как неправильные варианты:
# они тоже подходят к картинке, и ответ был бы спорным.
CARD_CONFLICTS = {
    "ad": {"kér", "tesz", "vesz", "kap", "eszik"},
    "gondolkodik": {"tanul", "tud", "akar"},
    "fut": {"megy", "jön"},
    "ír": {"gépel", "rajzol", "tanul", "dolgozik", "olvas"},
    "dolgozik": {"gépel", "ír", "tanul", "olvas"},
    "rajzol": {"ír", "játszik", "dolgozik"},
    "tanul": {"olvas", "ír", "gondolkodik", "dolgozik"},
}

# Telegram запоминает загруженную картинку: после первой отправки
# дальше шлём её по file_id, без повторной загрузки.
CARD_FILE_IDS = {}

VERB_INDEX = {v[0]: i for i, v in enumerate(VERBS_DATABASE)}

NO_CARDS_MSG = (
    "Нет картинок. Положи папку cards рядом с bot.py / "
    "No card images: put the cards folder next to bot.py"
)

CARDS_TXT = {
    "ru": {"q": "Что делает Réka?", "no": "Не то, попробуй ещё", "next": "Дальше", "score": "Счёт"},
    "en": {"q": "What is Réka doing?", "no": "Not that one, try again", "next": "Next", "score": "Score"},
    "es": {"q": "¿Qué hace Réka?", "no": "Esa no, prueba otra", "next": "Siguiente", "score": "Puntos"},
    "fr": {"q": "Que fait Réka ?", "no": "Pas celle-là, réessaie", "next": "Suivant", "score": "Score"},
    "de": {"q": "Was macht Réka?", "no": "Nicht das, versuch's nochmal", "next": "Weiter", "score": "Punkte"},
    "it": {"q": "Cosa fa Réka?", "no": "Non quella, riprova", "next": "Avanti", "score": "Punti"},
    "pl": {"q": "Co robi Réka?", "no": "Nie to, spróbuj jeszcze raz", "next": "Dalej", "score": "Wynik"},
    "uk": {"q": "Що робить Réka?", "no": "Не те, спробуй ще", "next": "Далі", "score": "Рахунок"},
    "zh": {"q": "Réka在做什么？", "no": "不是这个，再试试", "next": "下一张", "score": "得分"},
    "pt": {"q": "O que a Réka está fazendo?", "no": "Não é essa, tente de novo", "next": "Próxima", "score": "Pontos"},
}


# Цветные карточки: ключ -> (файл, русский, украинский, английский)
COLOR_CARDS = {
    "fekete": ("c_fekete.jpg", "чёрный", "чорний", "black"),
    "világoskék": ("c_vilagoskek.jpg", "голубой", "блакитний", "light blue"),
    "fehér": ("c_feher.jpg", "белый", "білий", "white"),
    "narancssárga": ("c_narancssarga.jpg", "оранжевый", "помаранчевий", "orange"),
    "rózsaszín": ("c_rozsaszin.jpg", "розовый", "рожевий", "pink"),
    "piros": ("c_piros.jpg", "красный", "червоний", "red"),
    "zöld": ("c_zold.jpg", "зелёный", "зелений", "green"),
    "sárga": ("c_sarga.jpg", "жёлтый", "жовтий", "yellow"),
}
COLOR_INDEX = {k: i for i, k in enumerate(COLOR_CARDS)}
COLOR_KEYS = list(COLOR_CARDS)
COLOR_Q = {
    "ru": "Какого цвета?", "en": "What color is it?", "uk": "Якого кольору?",
    "es": "¿De qué color es?", "fr": "De quelle couleur ?", "de": "Welche Farbe?",
    "it": "Di che colore è?", "pl": "Jaki to kolor?", "zh": "这是什么颜色？",
    "pt": "Qual é a cor?",
}


def color_name(lang, key):
    _, ru, uk, en = COLOR_CARDS[key]
    return ru if lang == "ru" else (uk if lang == "uk" else en)


def available_cards():
    """Ключи карточек, для которых картинка реально лежит в папке cards.
    'v:глагол' — глагол, 'c:цвет' — цвет."""
    out = [
        f"v:{hu}" for hu, fn in CARD_FILES.items()
        if os.path.exists(os.path.join(CARDS_DIR, fn))
    ]
    out += [
        f"c:{k}" for k, v in COLOR_CARDS.items()
        if os.path.exists(os.path.join(CARDS_DIR, v[0]))
    ]
    return out


def card_path(key):
    kind, name = key.split(":", 1)
    fn = CARD_FILES[name] if kind == "v" else COLOR_CARDS[name][0]
    return os.path.join(CARDS_DIR, fn)


def send_card(chat_id, user_id, replace_msg_id=None):
    """Присылает картинку Réka и 4 кнопки (глагол или цвет)."""
    state = active_trainings.setdefault(
        user_id, {"lang": None, "step": 0, "recent": []}
    )
    lang = state.get("lang") or "ru"
    t = CARDS_TXT.get(lang, CARDS_TXT["ru"])

    cards = available_cards()
    if not cards:
        bot.send_message(chat_id, NO_CARDS_MSG)
        return
    mode = state.get("card_mode", "a")
    if mode in ("v", "c"):
        cards = [c for c in cards if c.startswith(mode + ":")] or cards

    # одна и та же картинка возвращается не раньше чем через 3 других
    hist = state.setdefault("card_hist", [])
    blocked = hist[-min(3, len(cards) - 1):] if len(cards) > 1 else []
    pool = [c for c in cards if c not in blocked] or cards
    key = random.choice(pool)
    hist.append(key)
    del hist[:-6]

    kind, name = key.split(":", 1)
    if kind == "v":
        correct = name
        wrong_pool = [
            v[0] for v in VERBS_DATABASE
            if v[0] != correct and v[0] not in CARD_CONFLICTS.get(correct, ())
        ]
        options = random.sample(wrong_pool, 3) + [correct]
        random.shuffle(options)
        buttons = [
            InlineKeyboardButton(
                text=o, callback_data=f"cd:{VERB_INDEX[o]}:{VERB_INDEX[correct]}"
            )
            for o in options
        ]
        question = t["q"]
    else:
        correct = name
        others = [k for k in COLOR_KEYS if k != correct]
        options = random.sample(others, 3) + [correct]
        random.shuffle(options)
        buttons = [
            InlineKeyboardButton(
                text=o, callback_data=f"cl:{COLOR_INDEX[o]}:{COLOR_INDEX[correct]}"
            )
            for o in options
        ]
        question = COLOR_Q.get(lang, COLOR_Q["en"])

    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(*buttons)
    m = menu_txt(lang)
    markup.row(
        InlineKeyboardButton(text=m["mode"], callback_data="cs"),
        InlineKeyboardButton(text=exit_label(lang), callback_data="cq"),
    )

    state["last_card"] = key
    state["card_missed"] = False
    caption = f"{question} {random.choice(KAO_HAPPY)}"

    # Следующая карточка заменяет предыдущую в том же сообщении:
    # в чате и во вкладке «Медиа» не копятся десятки картинок.
    if replace_msg_id:
        try:
            file_id = CARD_FILE_IDS.get(key)
            if file_id:
                bot.edit_message_media(
                    InputMediaPhoto(file_id, caption=caption),
                    chat_id, replace_msg_id, reply_markup=markup,
                )
            else:
                with open(card_path(key), "rb") as f:
                    res = bot.edit_message_media(
                        InputMediaPhoto(f, caption=caption),
                        chat_id, replace_msg_id, reply_markup=markup,
                    )
                if getattr(res, "photo", None):
                    CARD_FILE_IDS[key] = res.photo[-1].file_id
            return
        except Exception as e:
            print(f"Не удалось заменить карточку, шлю новую: {e}")
            try:
                bot.delete_message(chat_id, replace_msg_id)
            except Exception:
                pass

    file_id = CARD_FILE_IDS.get(key)
    if file_id:
        bot.send_photo(chat_id, file_id, caption=caption, reply_markup=markup)
    else:
        with open(card_path(key), "rb") as f:
            msg = bot.send_photo(chat_id, f, caption=caption, reply_markup=markup)
        CARD_FILE_IDS[key] = msg.photo[-1].file_id


def drop_card_message(chat_id, msg_id):
    """Удаляем карточку из чата (если не вышло, хотя бы убираем кнопки)."""
    try:
        bot.delete_message(chat_id, msg_id)
    except Exception:
        try:
            bot.edit_message_reply_markup(chat_id, msg_id, reply_markup=None)
        except Exception:
            pass


def start_cards(chat_id, user_id):
    """Вход в игру: сначала короткая фраза от Réka, потом первая карточка."""
    lang = active_trainings.get(user_id, {}).get("lang") or "ru"
    send_reka_chat(chat_id, lang)
    time.sleep(1.0)
    show_card_menu(chat_id, lang)


@bot.message_handler(commands=["menu", "exit"])
def cmd_exit(message):
    all_users.add(message.from_user.id)
    exit_to_menu(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["cards"])
def cmd_cards(message):
    all_users.add(message.from_user.id)
    start_cards(message.chat.id, message.from_user.id)


@bot.callback_query_handler(
    func=lambda call: call.data in ("cn", "cx", "cq", "cs") or call.data.startswith(("cd:", "cl:", "cm:"))
)
def on_card_callback(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    state = active_trainings.setdefault(
        user_id, {"lang": None, "step": 0, "recent": []}
    )
    lang = state.get("lang") or "ru"
    t = CARDS_TXT.get(lang, CARDS_TXT["ru"])

    # выбор режима карточек
    if call.data.startswith("cm:"):
        state["card_mode"] = call.data.split(":")[1]
        state["card_ok"] = 0
        state["card_total"] = 0
        state["card_hist"] = []
        bot.answer_callback_query(call.id)
        try:
            bot.delete_message(chat_id, msg_id)
        except Exception:
            pass
        send_card(chat_id, user_id)
        return

    # сменить режим карточек
    if call.data == "cs":
        bot.answer_callback_query(call.id)
        drop_card_message(chat_id, msg_id)
        show_card_menu(chat_id, lang)
        return

    # выход из карточек
    if call.data == "cq":
        bot.answer_callback_query(call.id)
        drop_card_message(chat_id, msg_id)
        exit_to_menu(chat_id, user_id)
        return

    # нажатие на уже подсвеченную зелёную кнопку — ничего не делаем
    if call.data == "cx":
        bot.answer_callback_query(call.id)
        return

    # кнопка «Дальше» (на случай старых сообщений)
    if call.data == "cn":
        bot.answer_callback_query(call.id)
        try:
            bot.edit_message_reply_markup(chat_id, msg_id, reply_markup=None)
        except Exception:
            pass
        send_card(chat_id, user_id)
        return

    kind, chosen, correct = call.data.split(":")

    if chosen == correct:
        if kind == "cd":
            hu, ru, en, inf = VERBS_DATABASE[int(correct)]
            title = f"{hu} ({inf}) — {verb_name(lang, ru, en)}"
        else:
            ckey = COLOR_KEYS[int(correct)]
            title = f"{ckey} — {color_name(lang, ckey)}"
            hu = ckey
        state["card_total"] = state.get("card_total", 0) + 1
        if not state.get("card_missed"):
            state["card_ok"] = state.get("card_ok", 0) + 1
        caption = (
            f"{title}\n"
            f"{t['score']}: {state.get('card_ok', 0)}/{state['card_total']} "
            f"{random.choice(KAO_HAPPY)}"
        )
        # правильная кнопка становится зелёной (✅), остальные убираем
        old_kb = call.message.reply_markup.keyboard if call.message.reply_markup else []
        chosen_text = next(
            (b.text for row in old_kb for b in row if b.callback_data == call.data),
            hu,
        )
        green = InlineKeyboardMarkup()
        green.add(InlineKeyboardButton(text=f"✅ {chosen_text}", callback_data="cx"))
        bot.answer_callback_query(call.id, text=random.choice(KAO_GREAT))
        try:
            bot.edit_message_caption(
                caption=caption, chat_id=chat_id, message_id=msg_id,
                reply_markup=green,
            )
        except Exception:
            pass
        time.sleep(1.2)  # даём увидеть зелёный ответ
        send_card(chat_id, user_id, replace_msg_id=msg_id)
    else:
        state["card_missed"] = True
        bot.answer_callback_query(
            call.id, text=f"{random.choice(KAO_SAD)} {t['no']}"
        )
        old = call.message.reply_markup.keyboard if call.message.reply_markup else []
        flat = [b for row in old for b in row]
        opts = [
            b for b in flat
            if b.callback_data != call.data and b.callback_data.startswith(("cd:", "cl:"))
        ]
        ctrl = [b for b in flat if b.callback_data in ("cs", "cq")]
        new_markup = InlineKeyboardMarkup(row_width=2)
        new_markup.add(*opts)
        if ctrl:
            new_markup.row(*ctrl)
        bot.edit_message_reply_markup(chat_id, msg_id, reply_markup=new_markup)


@bot.message_handler(commands=["start", "reset", "verbs"])
def cmd_start(message):
    user_id = message.from_user.id
    all_users.add(user_id)

    current_lang = active_trainings.get(user_id, {}).get("lang")

    if NB_ON and current_lang not in LANGUAGES:
        if U(user_id).get("nb") and U(user_id)["nb"].get("items"):       # тетрадь уже есть (users.json потерялся): остаёмся на русском
            active_trainings[user_id] = {"lang": "ru", "step": 0, "recent": []}
            save_users()
            current_lang = "ru"
        else:
            nb_start(user_id, message.chat.id)                            # первое сообщение: выбор языка по-английски
            return
    if NB_ON and current_lang in LANGUAGES:
        new_state(user_id, current_lang)
        nb_start(user_id, message.chat.id)
        return
    if current_lang in LANGUAGES:
        new_state(user_id, current_lang)
        if U(user_id)["setup"] == "ready":
            bot.send_message(message.chat.id, T(current_lang, "welcome_back").format(kao=random.choice(KAO_HAPPY)),
                             reply_markup=main_keyboard(current_lang, user_id))
        else:
            start_onboarding(user_id, message.chat.id)
    else:
        new_state(user_id, None)
        bot.send_message(
            message.chat.id,
            f"{K_LANG} Выберите язык интерфейса / Choose your language:",
            reply_markup=get_language_keyboard(),
        )


# ---------------------------------------------------------- курс: 60 базовых глаголов по частоте
# Недели по 12 глаголов. Кортеж: (инфинитив, «он/она», «я», ru, en, фраза hu, фраза ru, фраза en).
# Форма «я» обязательно стоит во фразе: на ней строится вопрос «вставь форму».
VERB_COURSE = [
    # неделя 1: самые нужные
    ("lenni", "van", "vagyok", "быть", "to be", "Itt vagyok.", "Я здесь.", "I'm here."),
    ("menni", "megy", "megyek", "идти / ехать", "to go", "Haza megyek.", "Я иду домой.", "I'm going home."),
    ("jönni", "jön", "jövök", "приходить", "to come", "Holnap jövök.", "Завтра приду.", "I'm coming tomorrow."),
    ("csinálni", "csinál", "csinálok", "делать", "to do", "Nem csinálok semmit.", "Я ничего не делаю.", "I'm not doing anything."),
    ("akarni", "akar", "akarok", "хотеть", "to want", "Kávét akarok.", "Я хочу кофе.", "I want a coffee."),
    ("tudni", "tud", "tudok", "уметь / мочь", "to be able to", "Tudok úszni.", "Я умею плавать.", "I can swim."),
    ("látni", "lát", "látok", "видеть", "to see", "Látok egy autót.", "Я вижу машину.", "I see a car."),
    ("mondani", "mond", "mondok", "сказать", "to say", "Mondok valamit.", "Я скажу кое-что.", "I'm telling you something."),
    ("adni", "ad", "adok", "давать", "to give", "Adok egy almát.", "Я дам яблоко.", "I'll give an apple."),
    ("venni", "vesz", "veszek", "брать / покупать", "to buy", "Kenyeret veszek.", "Я покупаю хлеб.", "I'm buying bread."),
    ("enni", "eszik", "eszem", "есть (еду)", "to eat", "Sajtot eszem.", "Я ем сыр.", "I'm eating cheese."),
    ("inni", "iszik", "iszom", "пить", "to drink", "Vizet iszom.", "Я пью воду.", "I'm drinking water."),
    # неделя 2: быт и разговор
    ("szeretni", "szeret", "szeretek", "любить", "to love / like", "Szeretek kávét inni.", "Я люблю пить кофе.", "I like drinking coffee."),
    ("kérni", "kér", "kérek", "просить", "to ask for", "Egy teát kérek.", "Мне чай, пожалуйста.", "A tea, please."),
    ("kapni", "kap", "kapok", "получать", "to get", "Levelet kapok.", "Я получаю письмо.", "I'm getting a letter."),
    ("keresni", "keres", "keresek", "искать", "to look for", "Kulcsot keresek.", "Я ищу ключ.", "I'm looking for a key."),
    ("várni", "vár", "várok", "ждать", "to wait", "Várok a buszra.", "Я жду автобус.", "I'm waiting for the bus."),
    ("nyitni", "nyit", "nyitok", "открывать", "to open", "Ajtót nyitok.", "Я открываю дверь.", "I'm opening the door."),
    ("fizetni", "fizet", "fizetek", "платить", "to pay", "Kártyával fizetek.", "Я плачу картой.", "I'm paying by card."),
    ("segíteni", "segít", "segítek", "помогать", "to help", "Segítek neked.", "Я помогу тебе.", "I'll help you."),
    ("beszélni", "beszél", "beszélek", "говорить", "to speak", "Magyarul beszélek.", "Я говорю по-венгерски.", "I speak Hungarian."),
    ("tanulni", "tanul", "tanulok", "учить / учиться", "to learn", "Magyarul tanulok.", "Я учу венгерский.", "I'm learning Hungarian."),
    ("dolgozni", "dolgozik", "dolgozom", "работать", "to work", "Itt dolgozom.", "Я здесь работаю.", "I work here."),
    ("lakni", "lakik", "lakom", "жить (где-то)", "to live (somewhere)", "Budapesten lakom.", "Я живу в Будапеште.", "I live in Budapest."),
    # неделя 3: повседневные действия
    ("olvasni", "olvas", "olvasok", "читать", "to read", "Könyvet olvasok.", "Я читаю книгу.", "I'm reading a book."),
    ("írni", "ír", "írok", "писать", "to write", "Levelet írok.", "Я пишу письмо.", "I'm writing a letter."),
    ("hallani", "hall", "hallok", "слышать", "to hear", "Zenét hallok.", "Я слышу музыку.", "I hear music."),
    ("nézni", "néz", "nézek", "смотреть", "to watch", "Filmet nézek.", "Я смотрю фильм.", "I'm watching a film."),
    ("hallgatni", "hallgat", "hallgatok", "слушать", "to listen", "Zenét hallgatok.", "Я слушаю музыку.", "I'm listening to music."),
    ("aludni", "alszik", "alszom", "спать", "to sleep", "Jól alszom.", "Я хорошо сплю.", "I sleep well."),
    ("főzni", "főz", "főzök", "готовить (еду)", "to cook", "Levest főzök.", "Я варю суп.", "I'm making soup."),
    ("futni", "fut", "futok", "бежать", "to run", "Reggel futok.", "Я бегаю по утрам.", "I run in the morning."),
    ("játszani", "játszik", "játszom", "играть", "to play", "Gitáron játszom.", "Я играю на гитаре.", "I play the guitar."),
    ("tenni", "tesz", "teszek", "класть / ставить", "to put", "Cukrot teszek a kávéba.", "Я кладу сахар в кофе.", "I'm putting sugar in my coffee."),
    ("hozni", "hoz", "hozok", "приносить", "to bring", "Vizet hozok.", "Я принесу воду.", "I'll bring water."),
    ("vinni", "visz", "viszek", "нести / везти", "to carry / take", "Kávét viszek.", "Я несу кофе.", "I'm carrying coffee."),
    # неделя 4: мысли, общение, движение
    ("gondolkodni", "gondolkodik", "gondolkodom", "размышлять", "to think (ponder)", "Most gondolkodom.", "Я сейчас думаю.", "I'm thinking now."),
    ("rajzolni", "rajzol", "rajzolok", "рисовать", "to draw", "Rajzolok egy házat.", "Я рисую дом.", "I'm drawing a house."),
    ("gépelni", "gépel", "gépelek", "печатать", "to type", "Gyorsan gépelek.", "Я быстро печатаю.", "I type fast."),
    ("találkozni", "találkozik", "találkozom", "встречаться", "to meet", "Holnap találkozom egy barátommal.", "Завтра я встречаюсь с другом.", "I'm meeting a friend tomorrow."),
    ("kezdeni", "kezd", "kezdek", "начинать", "to start", "Most kezdek.", "Я начинаю сейчас.", "I'm starting now."),
    ("kérdezni", "kérdez", "kérdezek", "спрашивать", "to ask", "Kérdezek valamit.", "Я спрошу кое-что.", "I'm asking something."),
    ("válaszolni", "válaszol", "válaszolok", "отвечать", "to answer", "Gyorsan válaszolok.", "Я быстро отвечаю.", "I answer quickly."),
    ("ülni", "ül", "ülök", "сидеть", "to sit", "Itt ülök.", "Я сижу здесь.", "I'm sitting here."),
    ("állni", "áll", "állok", "стоять", "to stand", "Az ajtónál állok.", "Я стою у двери.", "I'm standing at the door."),
    ("sétálni", "sétál", "sétálok", "гулять", "to walk", "Parkban sétálok.", "Я гуляю в парке.", "I'm walking in the park."),
    ("utazni", "utazik", "utazom", "путешествовать", "to travel", "Vonattal utazom.", "Я еду на поезде.", "I'm travelling by train."),
    ("vezetni", "vezet", "vezetek", "водить", "to drive", "Autót vezetek.", "Я вожу машину.", "I drive a car."),
    # неделя 5: ещё полезное
    ("táncolni", "táncol", "táncolok", "танцевать", "to dance", "Esténként táncolok.", "Я танцую по вечерам.", "I dance in the evenings."),
    ("tanítani", "tanít", "tanítok", "преподавать", "to teach", "Angolt tanítok.", "Я преподаю английский.", "I teach English."),
    ("használni", "használ", "használok", "использовать", "to use", "Telefont használok.", "Я пользуюсь телефоном.", "I'm using a phone."),
    ("hívni", "hív", "hívok", "звать / звонить", "to call", "Taxit hívok.", "Я вызываю такси.", "I'm calling a taxi."),
    ("mosni", "mos", "mosok", "мыть / стирать", "to wash", "Ruhát mosok.", "Я стираю одежду.", "I'm washing clothes."),
    ("ismerni", "ismer", "ismerek", "знать (кого, что)", "to know (a person, a place)", "Ismerek egy éttermet.", "Я знаю один ресторан.", "I know a restaurant."),
    ("érteni", "ért", "értek", "понимать", "to understand", "Értek magyarul.", "Я понимаю по-венгерски.", "I understand Hungarian."),
    ("gondolni", "gondol", "gondolok", "думать о", "to think of", "Rád gondolok.", "Я думаю о тебе.", "I'm thinking of you."),
    ("hinni", "hisz", "hiszek", "верить", "to believe", "Hiszek neked.", "Я верю тебе.", "I believe you."),
    ("félni", "fél", "félek", "бояться", "to be afraid", "Nem félek.", "Я не боюсь.", "I'm not afraid."),
    ("sietni", "siet", "sietek", "спешить", "to hurry", "Nagyon sietek.", "Я очень спешу.", "I'm in a big hurry."),
    ("maradni", "marad", "maradok", "оставаться", "to stay", "Itthon maradok.", "Я остаюсь дома.", "I'm staying home."),
]
N_VERBS = len(VERB_COURSE)
PACK = 12                 # глаголов в «неделе» по умолчанию (ориентир для карты)
CYCLE_DAYS = 6            # дней подачи новых глаголов, на 7-й день тест
PASS_RATIO = 0.75         # доля верных ответов в тесте, чтобы неделя считалась сданной
PACE_DEFAULT = 2          # новых глаголов в день
PACE_MIN, PACE_MAX = 1, 4
WINDOWS = {"early": (7, 19), "std": (9, 21), "late": (11, 23)}   # окно, в котором приходят сообщения
CATCHUP = 120             # если бот молчал, сообщение запоздало не больше чем на 120 минут: шлём, иначе пропускаем
BONUS_MAX = 4             # сколько глаголов, помеченных «знаю», проверяем в тесте
CREDIT_SAMPLE = 4         # сколько уже закрытых в течение недели глаголов всё же спрашиваем в тесте
MILESTONES = [(5, "🌱"), (10, "🥉"), (20, "🥈"), (30, "🥇"), (45, "💎"), (N_VERBS, "👑")]


def v_tr(lang, vid):
    v = VERB_COURSE[vid]
    return v[3] if lang in ("ru", "uk") else v[4]


def v_ex_tr(lang, vid):
    v = VERB_COURSE[vid]
    return v[6] if lang in ("ru", "uk") else v[7]


def v_blank(vid):
    """Фраза с пропуском на месте формы «я»."""
    v = VERB_COURSE[vid]
    return re.sub(r"(?<!\w)" + re.escape(v[2]) + r"(?!\w)", "___", v[5], count=1, flags=re.IGNORECASE)



# Этапы пути: каждый этап = неделя из 12 глаголов. Название и цель показываем в сообщениях и в /progress.
STAGES = [
    {"name": {"ru": "Основа", "uk": "Основа", "en": "Foundation"},
     "goal": {"ru": "самые нужные глаголы: быть, идти, хотеть, видеть, есть, пить",
              "uk": "найпотрібніші дієслова: бути, йти, хотіти, бачити, їсти, пити",
              "en": "the most essential verbs: to be, go, want, see, eat, drink"}},
    {"name": {"ru": "Быт и разговор", "uk": "Побут і розмова", "en": "Daily life & talk"},
     "goal": {"ru": "просить, платить, говорить, учить, работать, жить",
              "uk": "просити, платити, говорити, вчити, працювати, жити",
              "en": "ask for, pay, speak, learn, work, live"}},
    {"name": {"ru": "Повседневные действия", "uk": "Щоденні дії", "en": "Everyday actions"},
     "goal": {"ru": "читать, писать, слушать, смотреть, готовить, играть",
              "uk": "читати, писати, слухати, дивитись, готувати, грати",
              "en": "read, write, listen, watch, cook, play"}},
    {"name": {"ru": "Мысли и движение", "uk": "Думки і рух", "en": "Thinking & moving"},
     "goal": {"ru": "думать, встречаться, начинать, спрашивать, гулять, водить",
              "uk": "думати, зустрічатися, починати, питати, гуляти, водити",
              "en": "think, meet, start, ask, walk, drive"}},
    {"name": {"ru": "Ещё полезное", "uk": "Ще корисне", "en": "More essentials"},
     "goal": {"ru": "преподавать, звонить, понимать, верить, бояться, оставаться",
              "uk": "викладати, дзвонити, розуміти, вірити, боятися, залишатися",
              "en": "teach, call, understand, believe, fear, stay"}},
]
INTENSITY = {"calm": 5, "normal": 9, "dense": 13}   # сообщений в день (сколько глаголов — задаёт темп)


def user_lang(user_id):
    return active_trainings.get(user_id, {}).get("lang") or "ru"





# ---------- озвучка: венгерское произношение голосовым сообщением (кнопка 🔊)
TTS_VOICE = os.getenv("TTS_VOICE", "hu-HU-NoemiNeural")   # венгерский женский голос Microsoft
TTS_RATE = os.getenv("TTS_RATE", "-10%")                   # чуть медленнее обычного, чтобы разобрать на слух
AUDIO_DIR = os.path.join(DATA_DIR, "audio")
AUDIO_IDS_FILE = os.path.join(DATA_DIR, "audio_ids.json")
AUDIO_BTN = "🔊"
AUDIO_FAIL = {
    "ru": "Не получилось озвучить, попробуй позже",
    "uk": "Не вдалося озвучити, спробуй пізніше",
    "en": "Couldn't make the audio, try again later",
}
_tts_lock = threading.Lock()


def _load_audio_ids():
    try:
        with open(AUDIO_IDS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_audio_ids = _load_audio_ids()   # {текст: file_id в Telegram}: повторно ничего не загружаем


def _save_audio_ids():
    try:
        with open(AUDIO_IDS_FILE, "w", encoding="utf-8") as f:
            json.dump(_audio_ids, f)
    except Exception as e:
        print(f"Не удалось сохранить audio_ids.json: {e}")


TTS_VOICES = {"венгерский": "hu-HU-NoemiNeural", "английский": "en-GB-SoniaNeural", "испанский": "es-ES-ElviraNeural",
              "немецкий": "de-DE-KatjaNeural", "французский": "fr-FR-DeniseNeural", "итальянский": "it-IT-ElsaNeural",
              "португальский": "pt-PT-RaquelNeural", "польский": "pl-PL-ZofiaNeural", "чешский": "cs-CZ-VlastaNeural",
              "румынский": "ro-RO-AlinaNeural", "украинский": "uk-UA-PolinaNeural", "русский": "ru-RU-SvetlanaNeural",
              "турецкий": "tr-TR-EmelNeural", "греческий": "el-GR-AthinaNeural", "японский": "ja-JP-NanamiNeural",
              "корейский": "ko-KR-SunHiNeural", "китайский": "zh-CN-XiaoxiaoNeural", "нидерландский": "nl-NL-ColetteNeural",
              "шведский": "sv-SE-SofieNeural", "финский": "fi-FI-NooraNeural", "сербский": "sr-RS-SophieNeural",
              "хорватский": "hr-HR-GabrijelaNeural", "болгарский": "bg-BG-KalinaNeural", "словацкий": "sk-SK-ViktoriaNeural"}


def voice_for(lang):
    return TTS_VOICES.get((lang or "").strip().lower(), TTS_VOICE)


def speech_file(text, voice=None):
    """Путь к mp3 с произношением. Каждый текст озвучивается один раз и лежит в кэше."""
    if edge_tts is None:
        return None
    voice = voice or TTS_VOICE
    os.makedirs(AUDIO_DIR, exist_ok=True)
    name = hashlib.sha1(f"{voice}|{TTS_RATE}|{text}".encode("utf-8")).hexdigest()[:16]
    path = os.path.join(AUDIO_DIR, f"{name}.mp3")
    with _tts_lock:
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
        tmp = path + ".part"
        asyncio.run(edge_tts.Communicate(text, voice, rate=TTS_RATE).save(tmp))
        os.replace(tmp, path)
    return path


def send_speech(chat_id, text, voice=None):
    """Присылает голосовое сообщение с произношением текста. True, если получилось."""
    text = text.strip()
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
                _audio_ids.pop(key, None)     # file_id устарел: озвучим заново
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
                os.remove(path)                    # файл больше не нужен: в Telegram есть file_id
            except OSError:
                pass
        return True
    except Exception as e:
        print(f"Ошибка озвучки «{text}»: {e}")
        return False


def _purge_audio_cache(max_age=6 * 3600):
    """Чистит папку с mp3: временные файлы не копятся."""
    try:
        now = time.time()
        for name in os.listdir(AUDIO_DIR):
            p = os.path.join(AUDIO_DIR, name)
            if os.path.isfile(p) and now - os.path.getmtime(p) > max_age:
                os.remove(p)
    except OSError:
        pass


_purge_audio_cache(0)


def audio_fail_text(lang):
    return AUDIO_FAIL.get(lang, AUDIO_FAIL["en"])




def budapest_now():
    return datetime.now(BUDAPEST_TZ)





# ---------------------------------------------------------------- хранилище прогресса
COURSE_FILE = os.path.join(DATA_DIR, "course.json")
_lock = threading.RLock()
_USER_DEFAULTS = {
    "pace": PACE_DEFAULT, "win": "std", "setup": None, "claimed": [], "learned": [],
    "cycle": None, "day": None, "test": None, "ach": [], "marked": [], "page": 0, "wkn": 0,
    "inten": "normal", "early": None, "next_btn": True, "kb_sent": False, "tidy": True, "pin_id": None, "trail": [], "kb_gone": False, "story": None, "nb": None,
}


def _parse_store_id(raw):
    mm = re.search(r"-?\d{5,}", raw or "")
    if not mm:
        return ""
    v = mm.group(0)
    if not v.startswith("-"):                                  # id канала без минуса и 100: добавляем сами
        v = "-100" + v if len(v) >= 10 else "-" + v
    return v


STORE_CHAT = _parse_store_id(os.getenv("STORE_CHAT_ID"))        # закрытый канал для копии тетради (пережить любые деплои)
print(f"Канал для копии тетради: {STORE_CHAT or 'не задан'} (из переменной: {(os.getenv('STORE_CHAT_ID') or '')!r})")
_backup_mid = {"id": None}


def _restore_backup():
    """Файла нет (чистый диск после деплоя): берём копию тетради из закрытого канала."""
    if not STORE_CHAT:
        return False
    try:
        chat = bot.get_chat(STORE_CHAT)
        pm = getattr(chat, "pinned_message", None)
        doc = getattr(pm, "document", None)
        if not doc:
            print("Копия тетради в канале не найдена (ещё нет закреплённого файла).")
            return False
        raw = bot.download_file(bot.get_file(doc.file_id).file_path)
        json.loads(raw.decode("utf-8"))                     # проверяем, что это валидный JSON
        with open(COURSE_FILE, "wb") as f:
            f.write(raw)
        _backup_mid["id"] = pm.message_id
        print(f"Тетрадь восстановлена из канала: {len(raw)} байт.")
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


_store = _load_course()   # {user_id: {...}}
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
        print(f"[backup] копия в канал: {len(data)} байт")
    except Exception as e:
        print(f"Не удалось отправить копию в канал: {e}")


def _schedule_backup():
    """Копия уходит не чаще раза в несколько секунд, чтобы не засыпать канал."""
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
            print(f"[save] {COURSE_FILE}: {os.path.getsize(COURSE_FILE)} байт, записей: {sum(len((u.get('nb') or {}).get('items') or []) for u in _store.values())}")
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


# ---------------------------------------------------------------- тексты
PT = {
    "ru": {
        "p_en": "я", "p_o": "он/она", "intro": "Глаголы дня", "example": "Фразы", "recall": "Вспомни",
        "quiz": "Мини-вопрос", "fill": "Вставь форму «я»:", "know": "✅ Знаю", "easy": "⏩ Слишком легко", "hard": "🐢 Слишком сложно",
        "pace_up": "Ок, глаголов в день: {n}. Со следующего дня.", "pace_down": "Ок, глаголов в день: {n}. Со следующего дня.",
        "know_ok": "Ок, проверю тебя в тесте. Вот следующий:", "stale": "Это сообщение уже устарело",
        "ob_hi": "{kao} Привет, я Réka! Каждый день я буду присылать пару венгерских глаголов: читай между делом, ничего открывать не нужно. "
                 "В конце недели короткий тест на пройденное.\n\nОтметь глаголы, которые ты уже знаешь. Если не знаешь ни одного, просто жми «Готово».",
        "ob_more": "▶️ Ещё глаголы", "ob_done": "✅ Готово", "ob_pace": "Сколько новых глаголов в день? Это можно поменять в /settings.",
        "pace_btn": "{n} в день", "pace_rec": "{n} в день · рекомендую", "ob_go": "Поехали! Первые глаголы уже летят 👇",
        "test_day": "🎯 Неделя пройдена: тест на {n} глаголов. Две минуты, один вопрос за раз.",
        "btn_test": "🎯 Начать тест", "recap": "Повторим неделю", "remind": "Тест всё ещё ждёт. Пока он не сдан, новых глаголов не будет: повторяем эту неделю.",
        "test_head": "🎯 Тест · вопрос {i} из {n}", "no_test": "Пока нечего проверять: глаголы ещё не приходили.",
        "pass": "✅ Тест сдан: {r} из {n}!", "fail": "❌ Тест не сдан: {r} из {n}, нужно {need}.", "wrong_list": "Эти глаголы вернутся:",
        "next_new": "Со следующего дня новые глаголы.", "next_repeat": "Повторяем их ещё раз ({n} шт.), потом снова тест.",
        "next_review": "Курс пройден, дальше повторение выученного.",
        "bonus_ok": "Знакомые глаголы подтвердились: {n}.", "bonus_bad": "Из «знаю» не подтвердились: {n}, они вернутся в программу.",
        "ach": "🏆 Достижение: выучено глаголов — {n} {e}",
        "progress": "📊 Твой путь", "learned": "Выучено глаголов: {n} из {t}", "week": "Неделя {n}: день {d} из {m}",
        "week_test": "Неделя {n}: пора на тест", "week_repeat": "Повторение: день {d} из {m}",
        "next_ach": "До следующей награды: {n}", "all_ach": "Все награды получены 👑", "map": "Карта:",
        "settings": "⚙️ Настройки\n\nГлаголов в день: {n}\nВремя сообщений: {a}:00–{b}:00",
        "win_early": "Рано", "win_std": "Днём", "win_late": "Поздно",
        "today_none": "Сегодня глаголов ещё нет. Загляну в {h}:00.", "today_test": "Сегодня день теста. Жми /test",
        "hint": "Всё приходит само, а «➡️ Дальше» ведёт по программе. Ещё: /settings, /test, /drill.",
        "drill_hint": "Выбери глагол для прописей:",
        "old_btn": "Бот обновился: теперь глаголы приходят сами. Команды: /settings, /test, /drill.",
        "stage_head": "📍 Этап {s} из {S}: «{name}»", "stage_line": "📍 Этап {s} из {S} «{name}» · день {d} из {m}",
        "stage_line_test": "📍 Этап {s} из {S} «{name}» · тест", "repeat_line": "🔁 Повтор этапа {s} · день {d} из {m}",
        "stage_goal": "Цель: {goal}.", "stage_learn": "Выучить ({n}):", "stage_how": "Как идём: {m} дней глаголы приходят сами, потом тест (нужно {p}% верных). Сдал, и этап пройден.",
        "stage_next": "Следующий этап: «{name}».", "stage_last": "Это последний этап.",
        "repeat_head": "🔁 Повторяем этап {s}: возвращаются глаголы ({n}):", "repeat_how": "Они придут ещё раз за {m} дн., потом снова тест.",
        "review_head": "🏁 Курс пройден! Дальше неделя повторения выученного ({n} глаголов).",
        "mix": "Вспомни прошлое", "day_recap": "Итог дня", "next_btn": "➡️ Дальше", "next_hint": "Внизу теперь кнопка «➡️ Дальше»: жми, когда захочешь продолжить, не дожидаясь сообщений. Убрать её можно в /settings.",
        "next_done": "На сегодня по плану всё ✅ Хочешь ещё? Держи вопрос:", "next_off": "Ок, убрал кнопку внизу.", "next_on": "Кнопка «➡️ Дальше» снова внизу.",
        "intensity": "Сообщений в день", "int_calm": "Спокойно", "int_normal": "Обычно", "int_dense": "Плотно", "btn_toggle_on": "Кнопка «Дальше»: вкл", "btn_toggle_off": "Кнопка «Дальше»: выкл",
        "test_in": "до теста: {n} дн.", "stage_left": "Осталось выучить: {n}", "tomorrow": "Завтра: новые глаголы.", "test_soon": "Дальше: тест. Жми «➡️ Дальше».",
        "go_test": "Погнали, тест!", "setup_first": "Сначала познакомимся:",
        "welcome_back": "{kao} Снова привет! Глаголы приходят сами. Твой прогресс всегда внизу.",
    },
    "uk": {
        "p_en": "я", "p_o": "він/вона", "intro": "Дієслова дня", "example": "Фрази", "recall": "Згадай",
        "quiz": "Міні-питання", "fill": "Встав форму «я»:", "know": "✅ Знаю", "easy": "⏩ Занадто легко", "hard": "🐢 Занадто складно",
        "pace_up": "Ок, дієслів на день: {n}. З наступного дня.", "pace_down": "Ок, дієслів на день: {n}. З наступного дня.",
        "know_ok": "Ок, перевірю тебе в тесті. Ось наступне:", "stale": "Це повідомлення вже застаріло",
        "ob_hi": "{kao} Привіт, я Réka! Щодня я надсилатиму кілька угорських дієслів: читай між справами, нічого відкривати не треба. "
                 "Наприкінці тижня короткий тест на пройдене.\n\nПпознач дієслова, які ти вже знаєш. Якщо не знаєш жодного, просто тисни «Готово».",
        "ob_more": "▶️ Ще дієслова", "ob_done": "✅ Готово", "ob_pace": "Скільки нових дієслів на день? Це можна змінити в /settings.",
        "pace_btn": "{n} на день", "pace_rec": "{n} на день · раджу", "ob_go": "Поїхали! Перші дієслова вже летять 👇",
        "test_day": "🎯 Тиждень пройдено: тест на {n} дієслів. Дві хвилини, одне питання за раз.",
        "btn_test": "🎯 Почати тест", "recap": "Повторимо тиждень", "remind": "Тест досі чекає. Поки він не здано, нових дієслів не буде: повторюємо цей тиждень.",
        "test_head": "🎯 Тест · питання {i} з {n}", "no_test": "Поки нічого перевіряти: дієслова ще не надходили.",
        "pass": "✅ Тест здано: {r} з {n}!", "fail": "❌ Тест не здано: {r} з {n}, потрібно {need}.", "wrong_list": "Ці дієслова повернуться:",
        "next_new": "З наступного дня нові дієслова.", "next_repeat": "Повторюємо їх ще раз ({n} шт.), потім знову тест.",
        "next_review": "Курс пройдено, далі повторення вивченого.",
        "bonus_ok": "Знайомі дієслова підтвердилися: {n}.", "bonus_bad": "З «знаю» не підтвердилися: {n}, вони повернуться в програму.",
        "ach": "🏆 Досягнення: вивчено дієслів — {n} {e}",
        "progress": "📊 Твій шлях", "learned": "Вивчено дієслів: {n} з {t}", "week": "Тиждень {n}: день {d} з {m}",
        "week_test": "Тиждень {n}: час на тест", "week_repeat": "Повторення: день {d} з {m}",
        "next_ach": "До наступної нагороди: {n}", "all_ach": "Усі нагороди отримано 👑", "map": "Карта:",
        "settings": "⚙️ Налаштування\n\nДієслів на день: {n}\nЧас повідомлень: {a}:00–{b}:00",
        "win_early": "Рано", "win_std": "Вдень", "win_late": "Пізно",
        "today_none": "Сьогодні дієслів ще немає. Загляну о {h}:00.", "today_test": "Сьогодні день тесту. Тисни /test",
        "hint": "Усе приходить само, а «➡️ Далі» веде за програмою. Ще: /settings, /test, /drill.",
        "drill_hint": "Обери дієслово для прописів:",
        "old_btn": "Бот оновився: тепер дієслова приходять самі. Команди: /settings, /test, /drill.",
        "stage_head": "📍 Етап {s} з {S}: «{name}»", "stage_line": "📍 Етап {s} з {S} «{name}» · день {d} з {m}",
        "stage_line_test": "📍 Етап {s} з {S} «{name}» · тест", "repeat_line": "🔁 Повтор етапу {s} · день {d} з {m}",
        "stage_goal": "Мета: {goal}.", "stage_learn": "Вивчити ({n}):", "stage_how": "Як ідемо: {m} днів дієслова приходять самі, потім тест (потрібно {p}% вірних). Склав, і етап пройдено.",
        "stage_next": "Наступний етап: «{name}».", "stage_last": "Це останній етап.",
        "repeat_head": "🔁 Повторюємо етап {s}: повертаються дієслова ({n}):", "repeat_how": "Вони прийдуть ще раз за {m} дн., потім знову тест.",
        "review_head": "🏁 Курс пройдено! Далі тиждень повторення вивченого ({n} дієслів).",
        "mix": "Згадай минуле", "day_recap": "Підсумок дня", "next_btn": "➡️ Далі", "next_hint": "Внизу тепер кнопка «➡️ Далі»: тисни, коли захочеш продовжити, не чекаючи повідомлень. Прибрати її можна в /settings.",
        "next_done": "На сьогодні за планом усе ✅ Хочеш ще? Тримай питання:", "next_off": "Ок, прибрав кнопку внизу.", "next_on": "Кнопка «➡️ Далі» знову внизу.",
        "intensity": "Повідомлень на день", "int_calm": "Спокійно", "int_normal": "Звичайно", "int_dense": "Щільно", "btn_toggle_on": "Кнопка «Далі»: увімк", "btn_toggle_off": "Кнопка «Далі»: вимк",
        "test_in": "до тесту: {n} дн.", "stage_left": "Лишилось вивчити: {n}", "tomorrow": "Завтра: нові дієслова.", "test_soon": "Далі: тест. Тисни «➡️ Далі».",
        "go_test": "Поїхали, тест!", "setup_first": "Спочатку познайомимось:",
        "welcome_back": "{kao} Знову привіт! Дієслова приходять самі. Твій прогрес завжди внизу.",
    },
    "en": {
        "p_en": "I", "p_o": "he/she", "intro": "Verbs of the day", "example": "Phrases", "recall": "Recall",
        "quiz": "Quick question", "fill": "Fill in the “I” form:", "know": "✅ I know it", "easy": "⏩ Too easy", "hard": "🐢 Too hard",
        "pace_up": "Okay, verbs per day: {n}. From tomorrow.", "pace_down": "Okay, verbs per day: {n}. From tomorrow.",
        "know_ok": "Okay, I'll check you in the test. Here's the next one:", "stale": "This message is out of date",
        "ob_hi": "{kao} Hi, I'm Réka! Every day I'll send you a couple of Hungarian verbs: just read them whenever, nothing to open. "
                 "At the end of the week there's a short test.\n\nMark the verbs you already know. If you know none, just tap “Done”.",
        "ob_more": "▶️ More verbs", "ob_done": "✅ Done", "ob_pace": "How many new verbs per day? You can change it in /settings.",
        "pace_btn": "{n} a day", "pace_rec": "{n} a day · recommended", "ob_go": "Let's go! The first verbs are on the way 👇",
        "test_day": "🎯 Week complete: a test on {n} verbs. Two minutes, one question at a time.",
        "btn_test": "🎯 Start the test", "recap": "Week recap", "remind": "The test is still waiting. Until it's passed there are no new verbs: we repeat this week.",
        "test_head": "🎯 Test · question {i} of {n}", "no_test": "Nothing to test yet: no verbs have arrived.",
        "pass": "✅ Test passed: {r} of {n}!", "fail": "❌ Test failed: {r} of {n}, need {need}.", "wrong_list": "These verbs come back:",
        "next_new": "New verbs start tomorrow.", "next_repeat": "We repeat them once more ({n}), then test again.",
        "next_review": "Course complete, now we review what you learned.",
        "bonus_ok": "Verbs you said you know, confirmed: {n}.", "bonus_bad": "Not confirmed from “I know”: {n}, they return to the plan.",
        "ach": "🏆 Achievement: verbs learned — {n} {e}",
        "progress": "📊 Your path", "learned": "Verbs learned: {n} of {t}", "week": "Week {n}: day {d} of {m}",
        "week_test": "Week {n}: test time", "week_repeat": "Repeat: day {d} of {m}",
        "next_ach": "Next reward in: {n}", "all_ach": "All rewards unlocked 👑", "map": "Map:",
        "settings": "⚙️ Settings\n\nVerbs per day: {n}\nMessage window: {a}:00–{b}:00",
        "win_early": "Early", "win_std": "Daytime", "win_late": "Late",
        "today_none": "No verbs yet today. I'll be back at {h}:00.", "today_test": "Today is test day. Tap /test",
        "hint": "Everything arrives by itself, and “➡️ Next” walks you through the program. Also: /settings, /test, /drill.",
        "drill_hint": "Pick a verb to practice:",
        "old_btn": "The bot was updated: verbs now arrive by themselves. Commands: /settings, /test, /drill.",
        "stage_head": "📍 Stage {s} of {S}: “{name}”", "stage_line": "📍 Stage {s} of {S} “{name}” · day {d} of {m}",
        "stage_line_test": "📍 Stage {s} of {S} “{name}” · test", "repeat_line": "🔁 Stage {s} repeat · day {d} of {m}",
        "stage_goal": "Goal: {goal}.", "stage_learn": "To learn ({n}):", "stage_how": "How it goes: {m} days the verbs arrive on their own, then a test ({p}% correct needed). Pass it and the stage is done.",
        "stage_next": "Next stage: “{name}”.", "stage_last": "This is the last stage.",
        "repeat_head": "🔁 Repeating stage {s}: these verbs come back ({n}):", "repeat_how": "They arrive once more over {m} days, then another test.",
        "review_head": "🏁 Course complete! Next is a review week of what you learned ({n} verbs).",
        "mix": "Remember earlier", "day_recap": "Day recap", "next_btn": "➡️ Next", "next_hint": "There's now a “➡️ Next” button at the bottom: tap it whenever you want to continue without waiting. You can remove it in /settings.",
        "next_done": "That's everything planned for today ✅ Want more? Here's a question:", "next_off": "Okay, button removed.", "next_on": "The “➡️ Next” button is back.",
        "intensity": "Messages per day", "int_calm": "Calm", "int_normal": "Normal", "int_dense": "Dense", "btn_toggle_on": "“Next” button: on", "btn_toggle_off": "“Next” button: off",
        "test_in": "test in {n} d", "stage_left": "Left to learn: {n}", "tomorrow": "Tomorrow: new verbs.", "test_soon": "Next: the test. Tap “➡️ Next”.",
        "go_test": "Let's go, the test!", "setup_first": "Let's meet first:",
        "welcome_back": "{kao} Hi again! Verbs arrive by themselves. Your progress is always at the bottom.",
    },
}


PT["ru"].update({
    "step_head": "➡️ Шаг {k} из {n} {bar}", "stage_line": "Этап {s} из {S} «{name}»",
    "why_intro": "Что делаем: знакомимся с глаголами дня. Зачем: чтобы слова стали знакомыми.",
    "why_ex": "Что делаем: смотрим глагол в живой фразе. Зачем: так он запоминается легче, чем в списке.",
    "why_recall": "Что делаем: вспоминаем слова дня. Зачем: вспоминание закрепляет сильнее, чем перечитывание.",
    "why_quiz": "Что делаем: проверяем себя. Зачем: каждый верный ответ идёт в зачёт недельного теста.",
    "why_mix": "Что делаем: смешиваем с прошлыми глаголами. Зачем: чтобы старые не забывались.",
    "why_form": "Что делаем: ставим глагол в форму «я». Зачем: форма в предложении, а не слово в вакууме.",
    "why_recap": "Что делаем: итог дня. Зачем: увидеть всё выученное сегодня разом.",
    "why_testday": "Что делаем: день теста. Зачем: пока не сдашь, неделя повторяется.",
    "why_quizp": "Что делаем: разминка перед тестом.", "why_remind": "Что делаем: напоминаю про тест.",
    "bonus": "✅ План на сегодня выполнен. 🎲 Бонус {k} из {m}: ещё один вопрос по этой неделе.",
    "all_done": "Всё на сегодня ✅ Следующее сообщение придёт завтра с {a}:00. Я пишу сама, жать ничего не нужно.",
    "btn_tidy_on": "Чистый чат: вкл", "btn_tidy_off": "Чистый чат: выкл",
})
PT["uk"].update({
    "step_head": "➡️ Крок {k} з {n} {bar}", "stage_line": "Етап {s} з {S} «{name}»",
    "why_intro": "Що робимо: знайомимось із дієсловами дня. Навіщо: щоб слова стали знайомими.",
    "why_ex": "Що робимо: дивимось дієслово в живій фразі. Навіщо: так воно запам'ятовується легше, ніж у списку.",
    "why_recall": "Що робимо: згадуємо слова дня. Навіщо: згадування закріплює сильніше, ніж перечитування.",
    "why_quiz": "Що робимо: перевіряємо себе. Навіщо: кожна вірна відповідь іде в залік тижневого тесту.",
    "why_mix": "Що робимо: змішуємо з минулими дієсловами. Навіщо: щоб старі не забувались.",
    "why_form": "Що робимо: ставимо дієслово у форму «я». Навіщо: форма в реченні, а не слово саме по собі.",
    "why_recap": "Що робимо: підсумок дня. Навіщо: побачити все вивчене сьогодні разом.",
    "why_testday": "Що робимо: день тесту. Навіщо: поки не складеш, тиждень повторюється.",
    "why_quizp": "Що робимо: розминка перед тестом.", "why_remind": "Що робимо: нагадую про тест.",
    "bonus": "✅ План на сьогодні виконано. 🎲 Бонус {k} з {m}: ще одне питання за цим тижнем.",
    "all_done": "Усе на сьогодні ✅ Наступне повідомлення прийде завтра з {a}:00. Я пишу сама, тиснути нічого не треба.",
    "btn_tidy_on": "Чистий чат: увімк", "btn_tidy_off": "Чистий чат: вимк",
})
PT["en"].update({
    "step_head": "➡️ Step {k} of {n} {bar}", "stage_line": "Stage {s} of {S} “{name}”",
    "why_intro": "What: meeting today's verbs. Why: so the words feel familiar.",
    "why_ex": "What: a verb in a real phrase. Why: it sticks better than in a list.",
    "why_recall": "What: recalling today's words. Why: recalling beats rereading.",
    "why_quiz": "What: checking yourself. Why: every right answer counts toward the weekly test.",
    "why_mix": "What: mixing in earlier verbs. Why: so the old ones don't fade.",
    "why_form": "What: putting a verb into the “I” form. Why: a form in a sentence, not a word in a vacuum.",
    "why_recap": "What: today's recap. Why: see everything you learned today at once.",
    "why_testday": "What: test day. Why: until you pass, the week repeats.",
    "why_quizp": "What: a warm-up before the test.", "why_remind": "What: a reminder about the test.",
    "bonus": "✅ Today's plan is done. 🎲 Bonus {k} of {m}: one more question from this week.",
    "all_done": "That's all for today ✅ My next message comes tomorrow from {a}:00. I write by myself, no need to tap anything.",
    "btn_tidy_on": "Tidy chat: on", "btn_tidy_off": "Tidy chat: off",
})


def T(lang, key):
    return (PT.get(lang) or PT["en"]).get(key) or PT["en"][key]


def main_prompt(lang):
    return T(lang, "hint")


# ---------------------------------------------------------------- цикл недели
def queue(uid, exclude=()):
    u = U(uid)
    skip = set(u["learned"]) | set(u["claimed"]) | set(exclude)
    return [i for i in range(N_VERBS) if i not in skip]


def new_cycle(uid, carry=(), repeat=False):
    u = U(uid)
    pace = u["pace"]
    learned = set(u["learned"])
    carry = [i for i in carry if i not in learned]
    review = False
    if repeat:
        plan = list(carry)
    else:
        size = pace * CYCLE_DAYS
        carry = carry[:size]
        plan = carry + queue(uid, carry)[: max(0, size - len(carry))]
    if not plan and u["learned"]:
        plan = random.sample(u["learned"], min(pace * CYCLE_DAYS, len(u["learned"])))
        review = True
    if not plan and u["claimed"]:                       # всё «знаю»: сначала проверим это
        plan = list(u["claimed"])[: pace * CYCLE_DAYS]
        u["claimed"] = [i for i in u["claimed"] if i not in plan]
    max_days = max(2, math.ceil(len(plan) / pace)) if repeat else CYCLE_DAYS
    u["wkn"] = u.get("wkn", 0) + (0 if repeat else 1)
    u["cycle"] = {"plan": plan, "idx": 0, "days": 0, "max_days": max_days, "state": "deliver", "pack": [],
                  "credited": [], "review": review, "repeat": repeat, "closed": False, "n": u["wkn"]}
    save_course()
    return u["cycle"]


def window(uid):
    return WINDOWS.get(U(uid)["win"], WINDOWS["std"])


def _slot_minutes(uid, today, n):
    """n сообщений равномерно по окну дня; первое сразу в начале окна."""
    a, b = window(uid)
    span = (b - a) * 60
    rnd = random.Random(uid * 7919 + today.toordinal())
    return [a * 60 + int(span * 0.93 * k / max(1, n - 1)) + (0 if k == 0 else rnd.randint(-5, 5)) for k in range(n)] if n > 1 else [a * 60]


def older_verbs(uid, today_ids):
    u = U(uid)
    c = u["cycle"] or {"pack": []}
    return [v for v in c["pack"] if v not in today_ids] + [v for v in u["learned"] if v not in today_ids and v not in c["pack"]]


def day_frames(uid, ids):
    """Список кадров дня. Сколько их, зависит от «плотности» в настройках; порядок всегда один и тот же."""
    u = U(uid)
    n = INTENSITY.get(u["inten"], INTENSITY["normal"])
    ex = [f"ex:{v}" for v in ids]
    quiz = [f"quiz:{v}" for v in ids]
    form = [f"form:{v}" for v in ids]
    mix = ["mix"] if older_verbs(uid, ids) else []
    canon = ["stage"] * 0 + ["intro"] + ex + ["recall"] + quiz + mix + form + ["recap"]
    priority = ["intro", "recall", "recap"] + quiz + ex + mix + form
    chosen = set(priority[:n])
    return [f for f in canon if f in chosen]


def stage_index(c):
    if not c or c.get("review"):
        return None
    plan = sorted(c["plan"])
    base = (plan[len(plan) // 2] if plan else 0) // PACK       # этап по «середине» недели: знакомые глаголы его не сдвигают
    return min(len(STAGES) - 1, base)


def stage_name(s, lang):
    n = STAGES[s]["name"]
    return n.get(lang) or n["en"]


def stage_goal(s, lang):
    g = STAGES[s]["goal"]
    return g.get(lang) or g["en"]


def stage_line(uid):
    lang = user_lang(uid)
    c = U(uid)["cycle"]
    s = stage_index(c)
    if s is None:
        return T(lang, "review_head").split("!")[0] + "!"
    key = "stage_line_test" if c["state"] == "test" else ("repeat_line" if c["repeat"] else "stage_line")
    return T(lang, key).format(s=s + 1, S=len(STAGES), name=stage_name(s, lang), d=min(max(c["days"], 1), c["max_days"]), m=c["max_days"])


def stage_text(uid):
    """Объяснение этапа: цель, что выучить, как проходим, что дальше. Приходит в первый день этапа."""
    lang = user_lang(uid)
    c = U(uid)["cycle"]
    s = stage_index(c)
    verbs = "\n".join(f"• {VERB_COURSE[v][0]} — {v_tr(lang, v)}" for v in c["plan"])
    if s is None:
        return T(lang, "review_head").format(n=len(c["plan"])) + "\n\n" + verbs
    if c["repeat"]:
        return (T(lang, "repeat_head").format(s=s + 1, n=len(c["plan"])) + "\n\n" + verbs + "\n\n"
                + T(lang, "repeat_how").format(m=c["max_days"]))
    parts = [T(lang, "stage_head").format(s=s + 1, S=len(STAGES), name=stage_name(s, lang)),
             T(lang, "stage_goal").format(goal=stage_goal(s, lang)), "",
             T(lang, "stage_learn").format(n=len(c["plan"])), verbs, "",
             T(lang, "stage_how").format(m=c["max_days"], p=int(PASS_RATIO * 100))]
    parts.append(T(lang, "stage_next").format(name=stage_name(s + 1, lang)) if s + 1 < len(STAGES) else T(lang, "stage_last"))
    return "\n".join(parts)


def build_day(uid, today, _depth=0):
    """Создаёт расписание дня."""
    u = U(uid)
    if u["cycle"] is None:
        new_cycle(uid)
    c = u["cycle"]
    if c["state"] == "deliver" and c["closed"]:
        c["state"] = "test"
    ids = []
    if c["state"] == "deliver":
        claimed, learned = set(u["claimed"]), set(u["learned"])
        while len(ids) < u["pace"] and c["idx"] < len(c["plan"]):
            vid = c["plan"][c["idx"]]
            c["idx"] += 1
            if vid not in claimed and (vid not in learned or c["review"]):
                ids.append(vid)
        c["pack"] += ids
        c["days"] += 1
        if c["idx"] >= len(c["plan"]) or c["days"] >= c["max_days"]:
            c["closed"] = True
        if not ids:
            c["state"] = "test"
    if c["state"] == "test" and not c["pack"] and _depth < 3:    # проверять нечего: начинаем следующую неделю
        new_cycle(uid)
        save_course()
        return build_day(uid, today, _depth + 1)
    if c["state"] == "deliver":
        names = day_frames(uid, ids)
        if MEMES and not c["review"]:
            names.insert(names.index("recap") if "recap" in names else len(names), "meme")   # фраза недели из мема
        if c["days"] == 1:
            names = ["stage"] + names            # в первый день этапа объясняем, где мы и что надо выучить
    else:
        names = ["testday", "recap", "quizp", "remind"]
    mins = _slot_minutes(uid, today, len(names))
    u["day"] = {"date": today.isoformat(), "state": c["state"], "ids": ids, "frames": [[n, m] for n, m in zip(names, mins)],
                "sent": [], "q": {}, "extra": 0}
    save_course()
    return u["day"]


# ---------------------------------------------------------------- карточки глаголов
def card_line(lang, vid, i=None):
    v = VERB_COURSE[vid]
    head = f"{i}. " if i else ""
    return f"{head}{v[0]} — {v_tr(lang, vid)}\n   {T(lang, 'p_en')} — {v[2]} · {T(lang, 'p_o')} — {v[1]}"


def audio_button(kind, vid, label=None):
    return InlineKeyboardButton(label or AUDIO_BTN, callback_data=f"au:{kind}:{vid}")


def audio_markup_v(vid):
    if edge_tts is None:
        return None
    kb = InlineKeyboardMarkup()
    kb.row(audio_button("v", vid))
    return kb


def intro_text(uid):
    lang = user_lang(uid)
    ids = U(uid)["day"]["ids"]
    body = "\n\n".join(card_line(lang, vid, i + 1) for i, vid in enumerate(ids))
    names = ", ".join(VERB_COURSE[vid][0] for vid in ids)
    return f"{random.choice(KAO_HAPPY)} {T(lang, 'intro')}: {names}\n{stage_line(uid)}\n\n{body}"


def intro_markup(uid):
    lang = user_lang(uid)
    ids = U(uid)["day"]["ids"]
    kb = InlineKeyboardMarkup()
    for vid in ids:
        row = []
        if edge_tts is not None:
            row.append(audio_button("v", vid, f"🔊 {VERB_COURSE[vid][0]}"))
        row.append(InlineKeyboardButton(T(lang, "know"), callback_data=f"kn:{vid}"))
        kb.row(*row)
    kb.row(InlineKeyboardButton(T(lang, "easy"), callback_data="pc:up"),
           InlineKeyboardButton(T(lang, "hard"), callback_data="pc:down"))
    return kb


def send_intro(uid):
    bot.send_message(uid, intro_text(uid), reply_markup=intro_markup(uid))


def send_example(uid):
    lang = user_lang(uid)
    ids = U(uid)["day"]["ids"]
    lines = [f"💬 {T(lang, 'example')}", ""]
    kb = InlineKeyboardMarkup()
    row = []
    for i, vid in enumerate(ids):
        v = VERB_COURSE[vid]
        lines.append(f"{i + 1}. {v[5]}\n   {v_ex_tr(lang, vid)}")
        if edge_tts is not None:
            row.append(audio_button("e", vid, f"🔊 {i + 1}"))
    if row:
        kb.row(*row)
    bot.send_message(uid, "\n".join(lines), reply_markup=kb if row else None)


def _spoiler_lines(lang, vids):
    plain, md = [], []
    for vid in vids:
        v = VERB_COURSE[vid]
        tr = v_tr(lang, vid)
        plain.append(f"{v[0]} — {tr}")
        md.append(f"{escape_markdown_v2(v[0])} — ||{escape_markdown_v2(tr)}||")
    return plain, md


def send_spoilers(uid, title, vids):
    lang = user_lang(uid)
    plain, md = _spoiler_lines(lang, vids)
    try:
        bot.send_message(uid, f"🧠 {escape_markdown_v2(title)}\n\n" + "\n".join(md), parse_mode="MarkdownV2")
    except Exception as e:
        print(f"Ошибка спойлера: {e}")
        bot.send_message(uid, f"🧠 {title}\n\n" + "\n".join(plain))


def send_ex(uid, vid):
    lang = user_lang(uid)
    v = VERB_COURSE[vid]
    kb = None
    if edge_tts is not None:
        kb = InlineKeyboardMarkup()
        kb.row(audio_button("e", vid))
    bot.send_message(uid, f"💬 {v[0]}\n\n{v[5]}\n{v_ex_tr(lang, vid)}", reply_markup=kb)


def send_mix(uid):
    u = U(uid)
    older = older_verbs(uid, u["day"]["ids"])
    if older:
        send_spoilers(uid, T(user_lang(uid), "mix"), random.sample(older, min(4, len(older))))


def send_day_recap(uid):
    lang = user_lang(uid)
    ids = U(uid)["day"]["ids"]
    lines = [f"📌 {T(lang, 'day_recap')}", ""]
    for vid in ids:
        v = VERB_COURSE[vid]
        lines.append(f"{card_line(lang, vid)}\n   {v[5]} — {v_ex_tr(lang, vid)}")
        lines.append("")
    bot.send_message(uid, "\n".join(lines).strip())


def send_form(uid, vid):
    send_quiz(uid, vid, qtype=2)


def send_quizp(uid):
    c = U(uid)["cycle"]
    pool = [v for v in c["pack"] if v not in c["credited"]] or list(c["pack"])
    if pool:
        send_quiz(uid, random.choice(pool))


def send_recall(uid):
    u = U(uid)
    c = u["cycle"]
    today_ids = list(u["day"]["ids"])
    older = [v for v in c["pack"] if v not in today_ids]
    vids = today_ids + random.sample(older, min(2, len(older)))
    send_spoilers(uid, T(user_lang(uid), "recall"), vids)


def send_recap(uid):
    c = U(uid)["cycle"]
    send_spoilers(uid, T(user_lang(uid), "recap"), list(c["pack"]))


# ---------------------------------------------------------------- вопросы
def make_q(uid, vid, qtype, lang):
    """Вопрос по глаголу. Тип 0: венгерский → перевод, 1: перевод → венгерский, 2: вставь форму «я»."""
    v = VERB_COURSE[vid]
    u = U(uid)
    seen = [i for i in set(u["learned"]) | set(u["claimed"]) | set((u["cycle"] or {}).get("pack", [])) if i != vid]
    others = [i for i in range(N_VERBS) if i != vid and i not in seen]
    random.shuffle(seen)
    random.shuffle(others)
    pool = seen + others
    if qtype == 2:
        correct = v[2]
        opts = [v[2], v[1], v[0]]
        prompt = f"{T(lang, 'fill')}\n\n{v_blank(vid)}\n({v_ex_tr(lang, vid)})"
    else:
        texts = []
        correct = v_tr(lang, vid) if qtype == 0 else v[0]
        prompt = f"{v[0]} — ?" if qtype == 0 else f"{v_tr(lang, vid)} — ?"
        for j in pool:
            t = v_tr(lang, j) if qtype == 0 else VERB_COURSE[j][0]
            if t != correct and t not in texts:
                texts.append(t)
            if len(texts) == 2:
                break
        opts = texts + [correct]
    random.shuffle(opts)
    return {"id": vid, "t": qtype, "prompt": prompt, "opts": opts, "ans": opts.index(correct), "done": False}


def send_quiz(uid, vid, qtype=None):
    lang = user_lang(uid)
    u = U(uid)
    q = make_q(uid, vid, random.choice((0, 1, 2)) if qtype is None else qtype, lang)
    u["day"]["q"][str(vid)] = q
    save_course()
    kb = InlineKeyboardMarkup()
    for k, o in enumerate(q["opts"]):
        kb.row(InlineKeyboardButton(o, callback_data=f"qz:{vid}:{k}"))
    bot.send_message(uid, f"🎯 {T(lang, 'quiz')}\n\n{q['prompt']}", reply_markup=kb)


def day_message(uid, frame):
    u = U(uid)
    lang = user_lang(uid)
    if frame == "intro":
        send_intro(uid)
    elif frame == "stage":
        send_stage(uid)
    elif frame.startswith("ex:"):
        send_ex(uid, int(frame.split(":")[1]))
    elif frame == "mix":
        send_mix(uid)
    elif frame == "recap" and u["day"]["state"] == "deliver":
        send_day_recap(uid)
    elif frame.startswith("form:"):
        send_form(uid, int(frame.split(":")[1]))
    elif frame == "quizp":
        send_quizp(uid)
    elif frame == "example":
        send_example(uid)
    elif frame == "recall":
        send_recall(uid)
    elif frame.startswith("quiz:"):
        send_quiz(uid, int(frame.split(":")[1]))
    elif frame == "meme":
        send_meme(uid)
    elif frame == "testday":
        send_test_invite(uid)
    elif frame == "recap":
        send_recap(uid)
    elif frame == "remind":
        bot.send_message(uid, T(lang, "remind"), reply_markup=test_invite_markup(lang))


def test_invite_markup(lang):
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton(T(lang, "btn_test"), callback_data="ts:go"))
    return kb


def send_test_invite(uid):
    lang = user_lang(uid)
    c = U(uid)["cycle"]
    bot.send_message(uid, T(lang, "test_day").format(n=len(c["pack"])), reply_markup=test_invite_markup(lang))


# ---------------------------------------------------------------- кнопка «➡️ Дальше»
NEXT_NAMES = {"ru": "➡️ Дальше", "uk": "➡️ Далі", "en": "➡️ Next"}


def next_label(lang):
    return NEXT_NAMES.get(lang) or NEXT_NAMES["en"]


NEXT_BTNS = {v.replace("\ufe0f", "") for v in NEXT_NAMES.values()}
NEXT_WORDS = {"дальше", "далі", "next", "далее", "ок", "окей", "ok", "okay", "да", "ага", "угу", "понял", "поняла", "ясно", "давай",
              "го", "продолжай", "continue", "добре", "так", "yes", "yep", "sure", "ладно", "хорошо", "+", "👍"}


def next_keyboard(lang):
    """Нижней клавиатуры больше нет: кнопка «Дальше» живёт под каждым сообщением. Старую клавиатуру этим убираем."""
    return ReplyKeyboardRemove()


@bot.callback_query_handler(func=lambda c: c.data == "nx:go")
def on_next_button(call):
    uid = call.from_user.id
    all_users.add(uid)
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    go_next(uid, call.message.chat.id)


PT["ru"].update({"do_spoiler": "👉 Вспомни перевод, потом нажми на скрытый текст и проверь себя.",
                 "do_pick": "👉 Выбери ответ кнопкой."})
PT["uk"].update({"do_spoiler": "👉 Згадай переклад, потім натисни на прихований текст і перевір себе.",
                 "do_pick": "👉 Обери відповідь кнопкою."})
PT["en"].update({"do_spoiler": "👉 Recall the translation, then tap the hidden text to check yourself.",
                 "do_pick": "👉 Pick an answer with a button."})


def step_prefix(uid, day, frame):
    """Шапка шага: номер, этап и «что делаем и зачем»."""
    lang = user_lang(uid)
    names = [n for n, _m in day["frames"] if n != "stage"]
    if frame not in names:
        return ""
    k, n = names.index(frame) + 1, len(names)
    head = T(lang, "step_head").format(k=k, n=n, bar="▰" * k + "▱" * (n - k))
    lines = [head]                                    # этап и прогресс уже есть в шапке над сообщением
    kind = frame.split(":")[0]
    key = "why_" + kind
    if key in PT["en"]:
        lines.append(T(lang, key))
    do = "do_pick" if kind in ("quiz", "form", "quizp") else ("do_spoiler" if kind in ("recall", "mix") else None)
    if kind == "meme":
        md = meme_mode(uid)
        do = "do_pick" if md == "quiz" else ("do_spoiler" if md in ("recall", "reverse") else None)
    if do:                                            # у остальных шагов подсказка «прочитай и жми Дальше» добавляется внизу
        lines.append(T(lang, do))
    return "\n".join(lines)


BONUS_MAX_DAY = 3
EARLY_DAYS_MAX = 2                                      # столько учебных дней можно открыть досрочно за календарный день


def go_next(uid, chat_id):
    """«Дальше»: следующий шаг программы прямо сейчас, с пояснением что и зачем."""
    lang = user_lang(uid)
    u = U(uid)
    if NB_ON:
        nb_next(uid, chat_id)
        return
    if u["setup"] != "ready":
        start_onboarding(uid, chat_id)
        return
    if u["test"]:
        text, kb = test_view(uid)
        bot.send_message(chat_id, text, reply_markup=kb)
        return
    now = budapest_now()
    day = u["day"]
    if not day or day["date"] != now.date().isoformat():
        day = build_day(uid, now.date())
    ensure_meme(uid, day)
    if day["state"] == "test":
        _prefix[chat_id] = T(lang, "go_test")
        reason = start_test(uid, chat_id)
        if reason:
            _prefix.pop(chat_id, None)
            bot.send_message(chat_id, reason)
        return
    if day["state"] == "done":
        bot.send_message(chat_id, T(lang, "tomorrow"))
        return
    skip = day.setdefault("skip", [])
    pending = [n for n, _m in day["frames"] if n not in day["sent"] or n in skip]
    if pending:
        name = pending[0]
        if name not in day["sent"]:
            day["sent"].append(name)
        if name in skip:
            skip.remove(name)
        save_course()
        pre = step_prefix(uid, day, name)
        if pre:
            _prefix[chat_id] = (_prefix[chat_id] + "\n\n" if _prefix.get(chat_id) else "") + pre
        day_message(uid, name)
        return
    day["extra"] = day.get("extra", 0) + 1
    save_course()
    c = u["cycle"]
    pool = [v for v in (c["pack"] if c else []) if v not in c["credited"]] or list(c["pack"] if c else []) or list(u["learned"])
    if day["extra"] > BONUS_MAX_DAY or not pool:
        early = u.get("early") or {}
        if early.get("date") != now.date().isoformat():
            early = {"date": now.date().isoformat(), "n": 0}
        if early["n"] >= EARLY_DAYS_MAX:
            bot.send_message(chat_id, T(lang, "all_done").format(a=window(uid)[0]))
            return
        early["n"] += 1
        u["early"] = early
        _prefix[chat_id] = T(lang, "early").format(k=early["n"], m=EARLY_DAYS_MAX)
        newday = build_day(uid, now.date())             # хочешь дальше: открываем следующий учебный день раньше срока
        names = [n for n, _m in newday["frames"]]
        newday["sent"], newday["skip"] = list(names), list(names)
        save_course()
        go_next(uid, chat_id)
        return
    _prefix[chat_id] = T(lang, "bonus").format(k=day["extra"], m=BONUS_MAX_DAY)
    send_quiz(uid, random.choice(pool))


# ---------------------------------------------------------------- чистый чат: в чате всегда одно сообщение
TIDY_VOICE_TTL = 240          # голосовое, если его всё же попросили, удаляется само через 4 минуты
_prefix = {}                  # chat_id -> шапка для следующего сообщения
_tidy_lock = threading.RLock()


def tidy_on(chat_id):
    try:
        return chat_id > 0 and bool(U(chat_id)["tidy"])
    except Exception:
        return False


def tidy_track(chat_id, mid, kind="card"):
    """Запоминаем id сообщения (в файле, чтобы переживало перезапуск): позже оно будет стёрто."""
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
    """Забираем всё, что сейчас висит в чате (и старую закреплённую карточку прошлых версий)."""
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


def _ready(chat_id):
    try:
        u = U(chat_id)
        return chat_id > 0 and u["setup"] == "ready" and bool(u["cycle"])
    except Exception:
        return False


def _passive(markup):
    """Нет кнопок-ответов: сообщение нужно просто прочитать."""
    if markup is None or isinstance(markup, ReplyKeyboardRemove):
        return True
    rows = getattr(markup, "keyboard", None)
    if not rows or isinstance(markup, ReplyKeyboardMarkup):
        return not rows
    return all(str(getattr(b, "callback_data", "")).startswith(("au:", "nx:")) for r in rows for b in r)


def _with_next(chat_id, markup):
    """Добавляет внизу кнопку «➡️ Дальше»: она всегда под рукой и не зависит от нижней клавиатуры Telegram."""
    if not _ready(chat_id) or not U(chat_id)["next_btn"]:
        return markup
    if isinstance(markup, ReplyKeyboardMarkup):
        return markup
    if markup is None or isinstance(markup, ReplyKeyboardRemove):
        markup = InlineKeyboardMarkup()
    elif not isinstance(markup, InlineKeyboardMarkup):
        return markup
    if not any(getattr(b, "callback_data", None) == "nx:go" for r in markup.keyboard for b in r):
        markup.row(InlineKeyboardButton(next_label(user_lang(chat_id)), callback_data="nx:go"))
    return markup


def _clear_old_keyboard(chat_id):
    """Один раз убираем нижнюю клавиатуру прошлых версий: временное сообщение сразу удаляется."""
    u = U(chat_id)
    if u.get("kb_gone"):
        return
    u["kb_gone"] = True
    try:
        tmp = _raw_send_message(chat_id, "·", reply_markup=ReplyKeyboardRemove())
        bot.delete_message(chat_id, tmp.message_id)
    except Exception:
        pass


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
    kind = "card"
    if tidy and isinstance(text, str) and not a and _ready(chat_id):
        _clear_old_keyboard(chat_id)
        if pre and not NB_ON and _passive(kw.get("reply_markup")):
            foot = T(user_lang(chat_id), "foot_next")
            text = text + "\n\n" + (escape_markdown_v2(foot) if kw.get("parse_mode") == "MarkdownV2" else foot)
        kw["reply_markup"] = _with_next(chat_id, kw.get("reply_markup"))
    try:
        sent = None
        if tidy and isinstance(text, str) and not a:
            sent = _send_screen(chat_id, text, dict(kw))
            if sent is not None:
                kind = "screen"
        if sent is None:
            sent = _raw_send_message(chat_id, text, *a, **kw)
    except Exception:
        if pre:
            _prefix[chat_id] = pre
        raise
    if tidy:
        _tidy_delete(chat_id, _tidy_take(chat_id))
        tidy_track(chat_id, getattr(sent, "message_id", None), kind)
        save_course()
    return sent


def _send_voice(chat_id, *a, **kw):
    sent = _raw_send_voice(chat_id, *a, **kw)
    tidy_track(chat_id, getattr(sent, "message_id", None), "voice")
    return sent


def _is_screen(chat_id, mid):
    try:
        return any(e[0] == mid and e[2] == "screen" for e in U(chat_id)["trail"])
    except Exception:
        return False


def _edit_message_text(text, chat_id=None, message_id=None, *a, **kw):
    """Сообщение с картинкой правится через подпись, обычное через текст: остальной код об этом не знает."""
    if chat_id is not None and tidy_on(chat_id) and _ready(chat_id):
        kw["reply_markup"] = _with_next(chat_id, kw.get("reply_markup"))
    if chat_id is not None and message_id is not None and _is_screen(chat_id, message_id):
        return _edit_screen(text, chat_id, message_id, kw)
    try:
        return _raw_edit_text(text, chat_id, message_id, *a, **kw)
    except Exception as e:
        if "no text in the message" in str(e) and chat_id is not None:
            return _edit_screen(text, chat_id, message_id, kw)
        raise


bot.send_message = _send_message
bot.send_voice = _send_voice
bot.edit_message_text = _edit_message_text


# ---------------------------------------------------------------- картинка Réka и прогресс в каждом сообщении
try:
    from PIL import Image
except Exception:                         # без Pillow картинка отправляется как есть, без проверки размера
    Image = None

import io
import base64
import html as _html

ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(DATA_DIR, "assets")          # картинка, присланная боту в Telegram: живёт в DATA_DIR
ADMIN_FILE = os.path.join(DATA_DIR, "admin.txt")
try:                                      # reka_img.py: картинка прямо в коде, чтобы не загружать файлы на GitHub
    import reka_img as _reka_img
except Exception:
    _reka_img = None
_reka_cache = {"key": None, "data": None}
_reka_fid = None                          # file_id картинки в Telegram: повторно её не загружаем


def _reka_file():
    for base in (UPLOAD_DIR, ASSET_DIR, ROOT_DIR):
        for ext in (".jpg", ".jpeg", ".png"):
            p = os.path.join(base, "reka" + ext)
            if os.path.isfile(p):
                return p
    return None


def reka_data():
    """Байты картинки Réka (квадрат) или None, если её нет нигде."""
    p = _reka_file()
    try:
        key = (p, os.path.getmtime(p)) if p else ("embedded", bool(_reka_img))
        if _reka_cache["key"] == key:
            return _reka_cache["data"]
        if p:
            with open(p, "rb") as f:
                data = f.read()
        elif _reka_img and getattr(_reka_img, "DATA", None):
            data = base64.b64decode(_reka_img.DATA)
        else:
            data = None
        _reka_cache["key"], _reka_cache["data"] = key, data
        return data
    except Exception as e:
        print(f"Не удалось прочитать картинку Réka: {e}")
        return None


def screen_header(uid):
    """Три строки над каждым сообщением: где мы, сколько сделано, когда тест."""
    lang = user_lang(uid)
    u = U(uid)
    if NB_ON:
        return nb_header(uid)
    c = u["cycle"]
    if not c:
        return ""
    learned, claimed = set(u["learned"]), set(u["claimed"])
    credited = set(c["credited"])
    s = stage_index(c)
    if s is None:
        return T(lang, "hub_review") + "\n" + T(lang, "hub_total").format(n=len(learned), t=N_VERBS)
    plan = sorted(set(c["plan"]) | claimed)
    k = len([v for v in plan if v in claimed or v in learned or v in credited])
    fill = round(12 * k / max(1, len(plan)))
    test = T(lang, "hub_test_today") if c["state"] == "test" else T(lang, "hub_test_in").format(n=max(1, c["max_days"] - c["days"] + 1))
    return "\n".join([
        T(lang, "hub_stage").format(s=s + 1, S=len(STAGES), name=stage_name(s, lang)),
        "▰" * fill + "▱" * (12 - fill) + f" {k}/{len(plan)}  ·  ⏳ {len(plan) - k}",
        test,
    ])


def _join_caption(head, text, parse_mode):
    if not head:
        return text
    if parse_mode == "MarkdownV2":
        head = escape_markdown_v2(head)
    elif parse_mode == "HTML":
        head = _html.escape(head)
    return head + "\n\n" + text


def _send_screen(chat_id, text, kw):
    """Сообщение с картинкой Réka сверху и прогрессом. Не вышло или не влезло в подпись: вернём None, уйдёт обычный текст."""
    global _reka_fid
    u = U(chat_id)
    if u["setup"] != "ready" or not u["cycle"]:
        return None
    if NB_ON and not NB_IMAGE:
        _photo_override.pop(chat_id, None)
        return None
    ov = _photo_override.pop(chat_id, None)            # картинка мема вместо картинки Réka
    data = ov[1] if ov else reka_data()
    if not data:
        return None
    cap = _join_caption(screen_header(chat_id), text, kw.get("parse_mode"))
    if len(cap) > 1024:
        return None
    kw.pop("disable_web_page_preview", None)
    fid = (_meme_fid.get(ov[0]) if ov else _reka_fid)
    for src in ([fid] if fid else []) + [None]:
        try:
            photo = src
            if photo is None:
                photo = io.BytesIO(data)
                photo.name = "reka.jpg"
            sent = bot.send_photo(chat_id, photo, caption=cap, **kw)
            try:
                if ov:
                    _meme_fid[ov[0]] = sent.photo[-1].file_id
                else:
                    _reka_fid = sent.photo[-1].file_id
            except Exception:
                pass
            return sent
        except Exception as e:
            if src is None:
                print(f"Картинка не отправилась, шлю текстом: {e}")
                return None
            if ov:
                _meme_fid.pop(ov[0], None)
            else:
                _reka_fid = None              # file_id устарел: загрузим картинку заново
    return None


def _edit_screen(text, chat_id, message_id, kw):
    cap = _join_caption(screen_header(chat_id), text, kw.get("parse_mode"))
    if len(cap) > 1024:
        cap = text[:1024]
    return bot.edit_message_caption(caption=cap, chat_id=chat_id, message_id=message_id,
                                    parse_mode=kw.get("parse_mode"), reply_markup=kw.get("reply_markup"))


# ---------------------------------------------------------------- фраза недели из венгерских мемов
try:                                      # meme_imgs.py: фразы и картинки прямо в коде
    import meme_imgs as _memes
    MEMES = list(_memes.MEMES)
except Exception:
    _memes, MEMES = None, []
_photo_override = {}                      # chat_id -> (ключ, байты): картинка для следующего экрана
_meme_fid = {}
_meme_bytes = {}

PT["ru"].update({
    "why_meme": "Что делаем: фраза недели из мема. Зачем: живая разговорная речь, как её правда говорят.",
    "meme_head": "😄 Фраза недели", "meme_recall": "Вспомни перевод", "meme_reverse": "Вспомни по-венгерски",
    "meme_pick": "Как это переводится?", "meme_note": "Что тут важно",
    "meme_new": "Новая фраза недели: она будет с нами всю неделю.",
})
PT["uk"].update({
    "why_meme": "Що робимо: фраза тижня з мему. Навіщо: жива розмовна мова, як її справді кажуть.",
    "meme_head": "😄 Фраза тижня", "meme_recall": "Згадай переклад", "meme_reverse": "Згадай угорською",
    "meme_pick": "Як це перекладається?", "meme_note": "Що тут важливо",
    "meme_new": "Нова фраза тижня: вона буде з нами весь тиждень.",
})
PT["en"].update({
    "why_meme": "What: the phrase of the week from a meme. Why: real spoken Hungarian, the way people say it.",
    "meme_head": "😄 Phrase of the week", "meme_recall": "Recall the translation", "meme_reverse": "Recall it in Hungarian",
    "meme_pick": "What does it mean?", "meme_note": "What matters here",
    "meme_new": "A new phrase of the week: it stays with us all week.",
})


def meme_of(uid):
    c = U(uid)["cycle"]
    if not MEMES or not c:
        return None
    return MEMES[(max(1, c.get("n", 1)) - 1) % len(MEMES)]


def meme_mode(uid):
    """День недели решает, что делаем с фразой: узнаём, вспоминаем, выбираем, вспоминаем наоборот."""
    c = U(uid)["cycle"]
    d = max(1, c["days"]) if c else 1
    return {1: "new", 2: "recall", 3: "quiz", 4: "note", 5: "reverse"}.get(d, "recall")


def meme_image(m):
    if m["id"] in _meme_bytes:
        return _meme_bytes[m["id"]]
    try:
        data = base64.b64decode("".join(_memes.IMGS[m["id"]]))
    except Exception:
        data = None
    _meme_bytes[m["id"]] = data
    return data


def send_meme(uid):
    lang = user_lang(uid)
    m = meme_of(uid)
    if not m:
        return
    mode = meme_mode(uid)
    esc = escape_markdown_v2
    tr = m["ru"]
    head = T(lang, "meme_head")
    img = meme_image(m)
    if img:
        _photo_override[uid] = (m["id"], img)
    kb = None
    if mode == "new":
        text = f"{head}\n\n{m['hu']}\n— {tr}\n\n💡 {m['note']}"
        bot.send_message(uid, text)
        return
    if mode == "quiz":
        others = [x["ru"] for x in MEMES if x["id"] != m["id"]]
        random.shuffle(others)
        opts = others[:2] + [tr]
        random.shuffle(opts)
        U(uid)["day"]["mq"] = {"ans": opts.index(tr), "opts": opts, "done": False, "id": m["id"]}
        save_course()
        kb = InlineKeyboardMarkup()
        for k, o in enumerate(opts):
            kb.row(InlineKeyboardButton(o[:60], callback_data=f"mq:{k}"))
        bot.send_message(uid, f"{head} · {T(lang, 'meme_pick')}\n\n{m['hu']}", reply_markup=kb)
        return
    try:
        if mode == "reverse":
            body = f"{esc(head)} · {esc(T(lang, 'meme_reverse'))}\n\n{esc(tr)}\n||{esc(m['hu'])}||"
        elif mode == "note":
            body = f"{esc(head)}\n\n{esc(m['hu'])}\n||{esc(tr)}||\n\n💡 ||{esc(m['note'])}||"
        else:
            body = f"{esc(head)} · {esc(T(lang, 'meme_recall'))}\n\n{esc(m['hu'])}\n||{esc(tr)}||"
        bot.send_message(uid, body, parse_mode="MarkdownV2")
    except Exception as e:
        print(f"Ошибка фразы недели: {e}")
        bot.send_message(uid, f"{head}\n\n{m['hu']}\n— {tr}")


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("mq:"))
def on_meme_quiz(call):
    uid = call.from_user.id
    lang = user_lang(uid)
    try:
        q = (U(uid)["day"] or {}).get("mq")
        k = int(call.data.split(":")[1])
        if not q or q["done"] or not 0 <= k < len(q["opts"]):
            bot.answer_callback_query(call.id, T(lang, "stale"))
            return
        q["done"] = True
        save_course()
        m = next((x for x in MEMES if x["id"] == q["id"]), None)
        right = k == q["ans"]
        bot.answer_callback_query(call.id, "✅" if right else "❌")
        head = "✅" if right else f"❌ {q['opts'][k]} → ✅"
        bot.edit_message_text(f"{T(lang, 'meme_head')}\n\n{m['hu']}\n{head} {m['ru']}\n\n💡 {m['note']}",
                              call.message.chat.id, call.message.message_id)
    except Exception as e:
        print(f"Ошибка вопроса по фразе: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


# ================================================================ ТЕТРАДЬ: всё венгерское, что встретил, раскладывается по полкам
NB_ON = os.getenv("REKA_MODE", "tetrad") != "course"

# Встроенный мини-словарь: переводит самые ходовые слова, даже когда ИИ недоступен.
CORE_RAW = """
én=я;te=ты;ő=он, она;mi=мы;ti=вы;ők=они;ez=это;az=то, тот;itt=здесь;ott=там;igen=да;nem=нет;és=и;vagy=или;de=но
hogy=что, как;nagyon=очень;jó=хороший;rossz=плохой;nagy=большой;kicsi=маленький;új=новый;régi=старый;szép=красивый
sok=много;kevés=мало;minden=всё;semmi=ничего;valaki=кто-то;ki=кто;mit=что;hol=где;mikor=когда;miért=почему;hogyan=как
mennyi=сколько;van=есть, быть;lesz=будет;megy=идти;jön=приходить;csinál=делать;mond=говорить;lát=видеть;hall=слышать
tud=мочь, знать;akar=хотеть;kell=нужно;szeret=любить;eszik=есть, кушать;iszik=пить;alszik=спать;dolgozik=работать
tanul=учить;ad=давать;vesz=брать, покупать;kér=просить;kap=получать;talál=находить;keres=искать;néz=смотреть;hív=звать
él=жить;lakik=проживать;ír=писать;olvas=читать;vár=ждать;kezd=начинать;segít=помогать;gondol=думать;tetszik=нравиться
érez=чувствовать;ért=понимать;beszél=разговаривать;fizet=платить;hoz=приносить;visz=нести, везти;ül=сидеть;áll=стоять
nyit=открывать;zár=закрывать;ember=человек;nap=день, солнце;idő=время, погода;év=год;hét=неделя, семь;hónap=месяц
óra=час, урок;perc=минута;ház=дом;lakás=квартира;szoba=комната;város=город;utca=улица;ország=страна;víz=вода;étel=еда
kenyér=хлеб;tej=молоко;kávé=кофе;sör=пиво;bor=вино;pénz=деньги;munka=работа;iskola=школа;barát=друг;család=семья
anya=мама;apa=папа;gyerek=ребёнок;férfi=мужчина;nő=женщина;fiú=парень, мальчик;lány=девушка, девочка;név=имя
kéz=рука;fej=голова;szem=глаз;autó=машина;busz=автобус;vonat=поезд;út=дорога;jegy=билет;bolt=магазин;piac=рынок
étterem=ресторан;telefon=телефон;virág=цветок;csokor=букет;könyv=книга;zene=музыка;film=фильм;élet=жизнь
szerelem=любовь;szó=слово;kérdés=вопрос;probléma=проблема;hely=место;dolog=вещь;reggel=утро;este=вечер
éjszaka=ночь;ma=сегодня;holnap=завтра;tegnap=вчера;most=сейчас;mindig=всегда;soha=никогда;még=ещё;már=уже
aztán=потом;akkor=тогда;csak=только;is=тоже;köszönöm=спасибо;kérem=пожалуйста;bocsánat=извините;szia=привет
viszlát=пока;szívesen=охотно, пожалуйста;segítség=помощь;egy=один;kettő=два;három=три;négy=четыре;öt=пять;hat=шесть
nyolc=восемь;kilenc=девять;tíz=десять;száz=сто;ezer=тысяча;fehér=белый;fekete=чёрный;piros=красный;kék=синий
zöld=зелёный;sárga=жёлтый;közel=близко;messze=далеко;jobb=правый, лучше;bal=левый;drága=дорогой;olcsó=дешёвый
meleg=тёплый;hideg=холодный;gyors=быстрый;lassú=медленный;könnyű=лёгкий;nehéz=трудный;igaz=правда;fontos=важный
érdekes=интересный;vicces=смешной;éhes=голодный;fáradt=усталый;boldog=счастливый;szomorú=грустный;beteg=больной
kész=готов;ajándék=подарок;kutya=собака;macska=кошка;tél=зима;nyár=лето;eső=дождь;hó=снег
"""
CORE = {}
for _p in CORE_RAW.replace("\n", ";").split(";"):
    if "=" in _p:
        _h, _r = _p.split("=", 1)
        CORE[_h.strip().lower()] = _r.strip()
CORE_LIST = sorted(CORE)

FOLDERS = ["Глаголы", "Существительные", "Прилагательные и наречия", "Служебные слова", "Фразы и выражения", "Сленг",
           "Места", "Музыка и фильмы", "Числа и время", "Разное"]
POS_FOLDER = {"verb": "Глаголы", "noun": "Существительные", "adj": "Прилагательные и наречия", "adv": "Прилагательные и наречия",
              "function": "Служебные слова", "phrase": "Фразы и выражения", "slang": "Сленг", "place": "Места",
              "song": "Музыка и фильмы", "number": "Числа и время", "other": "Разное"}
OLD_TOPIC = {"Прилагательные": "Прилагательные и наречия"}
DEFAULT_LANG = "Венгерский"
FLAGS = {"Венгерский": "🇭🇺", "Английский": "🇬🇧", "Испанский": "🇪🇸", "Немецкий": "🇩🇪", "Французский": "🇫🇷", "Итальянский": "🇮🇹",
         "Португальский": "🇵🇹", "Русский": "🇷🇺", "Украинский": "🇺🇦", "Польский": "🇵🇱", "Чешский": "🇨🇿", "Словацкий": "🇸🇰",
         "Румынский": "🇷🇴", "Сербский": "🇷🇸", "Хорватский": "🇭🇷", "Болгарский": "🇧🇬", "Греческий": "🇬🇷", "Турецкий": "🇹🇷",
         "Арабский": "🇸🇦", "Иврит": "🇮🇱", "Японский": "🇯🇵", "Китайский": "🇨🇳", "Корейский": "🇰🇷", "Хинди": "🇮🇳",
         "Нидерландский": "🇳🇱", "Голландский": "🇳🇱", "Шведский": "🇸🇪", "Норвежский": "🇳🇴", "Датский": "🇩🇰", "Финский": "🇫🇮",
         "Эстонский": "🇪🇪", "Латышский": "🇱🇻", "Литовский": "🇱🇹", "Грузинский": "🇬🇪", "Армянский": "🇦🇲", "Казахский": "🇰🇿",
         "Вьетнамский": "🇻🇳", "Тайский": "🇹🇭", "Индонезийский": "🇮🇩", "Персидский": "🇮🇷", "Албанский": "🇦🇱",
         "Словенский": "🇸🇮", "Македонский": "🇲🇰", "Белорусский": "🇧🇾", "Азербайджанский": "🇦🇿", "Узбекский": "🇺🇿",
         "Латинский": "🏛️", "Латынь": "🏛️"}


LANG_CHOICES = ["Венгерский", "Английский", "Испанский", "Немецкий", "Французский", "Итальянский",
                "Португальский", "Польский", "Чешский", "Румынский", "Украинский", "Турецкий"]


def nb_flag(lang):
    return FLAGS.get(lang, "🌍")
NB_IMAGE = os.getenv("NB_IMAGE", "") == "1"          # картинка Réka над записью: по умолчанию выключена

NB_PROMPT = (
    "Ты словарь-помощник для русскоговорящего, который учит языки. Он прислал слово, фразу, название места, песни или фильма. "
    "Правила языка: если текст на русском, переведи его на венгерский (lang = Венгерский). Если текст на другом языке "
    "(венгерский, английский, испанский, немецкий и любой другой), оставь его на этом языке, исправив явные опечатки, "
    "и переведи на русский; lang = название этого языка по-русски с большой буквы (Английский, Испанский...). "
    "Верни ТОЛЬКО JSON без пояснений: "
    '{"lang":"язык слова","pos":"verb|noun|adj|adv|function|phrase|slang|place|song|number|other",'
    '"word":"слово или фраза на изучаемом языке","ru":"перевод на русский",'
    '"note":"коротко по-русски (до 110 символов): форма, употребление, нюанс"}. '
    "pos: verb глагол; noun существительное; adj прилагательное; adv наречие; function местоимение, союз, предлог, частица "
    "(например míg, de, is, csak); phrase фраза из двух слов и больше или устойчивое выражение; slang сленг; "
    "place заведение, улица, город; song песня, исполнитель или фильм; number число или часть времени; other остальное. "
    "В word пиши РОВНО ту форму слова, которую прислал пользователь, исправив только явные опечатки. НЕ приводи глагол к инфинитиву или словарной форме, "
    "НЕ меняй лицо, число и время: lesz остаётся lesz (а не lenni), megyek остаётся megyek (а не menni), went остаётся went. "
    "Начальную форму укажи в note, например «lesz: будет, форма глагола lenni». Если пользователь прислал инфинитив, это отдельное слово. "
    "Переводи ровно ту форму, что написана: единственное число переводи единственным, множественное множественным, не меняй число и время. "
    "Если у слова несколько частых значений, дай до трёх через запятую, самое частое первым. "
    "Если слово бывает разными частями речи, в ru напиши каждую отдельно через точку с запятой с пометкой: "
    "«гл. обращаться, относиться; сущ. угощение, лакомство» (пометки: гл., сущ., прил., нареч., предл., союз, межд.). "
    "Фразовые глаголы и устойчивые выражения переводи как единое целое, а не по словам: put up with значит терпеть, give up бросить, "
    "look after присматривать, get to me задевать (его) или доставать, come across наткнуться; не отбрасывай частицы и предлоги из записи и не обрезай фразу. "
    "Для фраз и разговорных выражений сначала определи, нет ли тут идиомы или фразового глагола, и переведи смысл так, как сказал бы носитель русского, "
    "а не дословно по словам: «will always get to me» значит «всегда будет меня задевать», а не «обращаться ко мне». "
    "В note пиши только то, в чём уверен (часть речи, форма, нюанс употребления), ничего не угадывай. "
    "Не выдумывай: если не уверен, так и скажи в note. Если это не слово и не фраза, верни pos other, word и ru пустые."
)


def _nb_norm(w):
    return re.sub(r"[^\w]", "", (w or "").lower())


# ---------------------------------------------------------------- язык интерфейса (ru / en)
_ui = threading.local()
LANGNAMES_EN = {"Венгерский": "Hungarian", "Английский": "English", "Испанский": "Spanish", "Немецкий": "German", "Французский": "French",
                "Итальянский": "Italian", "Португальский": "Portuguese", "Польский": "Polish", "Чешский": "Czech", "Румынский": "Romanian",
                "Украинский": "Ukrainian", "Турецкий": "Turkish", "Русский": "Russian"}
# {} в строке это место для подставляемого значения (число, слово, имя языка)
EN_UI = [
    ("⏭ Знаю, пропустить", "⏭ I know it, skip"),
    ("↩️ Предыдущий вопрос", "↩️ Previous question"), ("↩️ Ответить заново", "↩️ Answer again"), ("Назад некуда", "Nowhere to go back"),
    ("Ошибка: {}", "Mistake: {}"),
    ("💡 слов: {} · ", "💡 words: {} · "),
    ("⭐ В актуальные", "⭐ Mark as current"), ("⭐ Убрать из актуальных", "⭐ Remove from current"), ("⭐ Только актуальные", "⭐ Only current"),
    ("⭐ Добавила в актуальные", "⭐ Added to current"), ("Убрала из актуальных", "Removed from current"),
    ("🧪 Тест: на каком языке?", "🧪 Test: which language?"), ("🌍 Все языки · {}", "🌍 All languages · {}"),
    ("🎓 Я выучил", "🎓 I've learned it"), ("🎓 Выученные · {}", "🎓 Learned · {}"), ("🎓 Выучено · слов: {}", "🎓 Learned · words: {}"),
    ("🎓 Выучено · слов: {} · стр. {}/{}", "🎓 Learned · words: {} · page {}/{}"),
    ("↩️ Вернуть в тетрадь", "↩️ Back to the notebook"), ("⬅️ К выученным", "⬅️ To learned"),
    ("🎓 Переехало в выученные", "🎓 Moved to learned"), ("↩️ Вернула в тетрадь", "↩️ Moved back to the notebook"),
    ("Нажми слово: перевод и кнопка «↩️ Вернуть в тетрадь».", "Tap a word: translation and the “↩️ Back to the notebook” button."),
    ("Пока пусто. Нажми «🎓 Я выучил» у слова, и оно переедет сюда.", "Nothing here yet. Tap “🎓 I've learned it” on a word and it moves here."),
    ("💡 {}", "💡 {}"), ("🔊 Слово", "🔊 Word"), ("🔍 Перепроверить", "🔍 Recheck"), ("🌐 Не тот язык", "🌐 Wrong language"),
    ("✏️ Изменить перевод", "✏️ Edit translation"), ("✏️ Изменить слово", "✏️ Edit word"), ("🗑 Удалить", "🗑 Delete"),
    ("Варианты пока не загрузились, нажми «📖 Обновить».", "Variations haven't loaded yet, press “📖 Refresh”."),
    ("🔊 Варианты", "🔊 Variations"), ("📖 Обновить", "📖 Refresh"), ("⬅️ К списку", "⬅️ To the list"), ("📚 Тетрадь", "📚 Notebook"),
    ("Варианты:", "Variations:"), ("📚 Тетрадь Réka · записей: {}", "📚 Réka Notebook · entries: {}"), ("📖 Варианты", "📖 Variations"),
    ("🔊 Послушать", "🔊 Listen"), ("📝 Уже есть в тетради · {}", "📝 Already in the notebook · {}"), ("📝 Записала · {}", "📝 Saved · {}"),
    ("⚠️ Перевести не вышло: {}. Запись сохранена, попробую ещё раз.", "⚠️ Translation failed: {}. The entry is saved, I'll try again."),
    ("ИИ не ответил", "the AI didn't respond"),
    ("Не поняла, что тут сохранить. Пришли слово, фразу, место или песню, на любом языке.", "I couldn't tell what to save here. Send a word, a phrase, a place or a song, in any language."),
    ("📝 Записала {}:", "📝 Saved {}:"), ("🔔 Слово каждый час: вкл", "🔔 Word every hour: on"), ("🔕 Слово каждый час: выкл", "🔕 Word every hour: off"),
    ("🧪 Тест", "🧪 Test"), ("📚 Твоя тетрадь. Выбери язык.", "📚 Your notebook. Choose a language."),
    ("📚 Тетрадь пока пустая. Напиши мне любое слово, фразу, место или песню на любом языке, и я положу её на нужную полку.",
     "📚 The notebook is empty for now. Write me any word, phrase, place or song in any language and I'll put it on the right shelf."),
    ("{} · слов: {}", "{} · words: {}"), ("{} · слов: {} · стр. {}/{}", "{} · words: {} · page {}/{}"),
    ("Нажми слово, чтобы удалить.", "Tap a word to delete it."), ("Нажми слово: перевод, варианты и озвучка.", "Tap a word: translation, variations and audio."),
    ("✅ Готово", "✅ Done"), ("⬅️ Языки", "⬅️ Languages"), ("📚 Назад", "📚 Back"), ("🗑 Удалить слова", "🗑 Delete words"), ("все слова", "all words"), ("все языки", "all languages"),
    ("🧪 Тест: выбери слова ({})", "🧪 Test: choose words ({})"), ("Выбрано: {} из {}. Нажимай на слова, чтобы отметить.", "Selected: {} of {}. Tap words to mark them."),
    ("Тут пока нет слов с переводом.", "No words with a translation here yet."), ("☑️ Все", "☑️ All"), ("⬜ Сбросить", "⬜ Clear"),
    ("Режим: ✍️ печатать ответ", "Mode: ✍️ type the answer"), ("Режим: 🔘 варианты ответа", "Mode: 🔘 multiple choice"),
    ("▶️ Начать тест ({})", "▶️ Start test ({})"), ("🧠 Грамматика: слова во временах", "🧠 Grammar: your words in sentences"),
    ("слов: {}, букв: {}", "words: {}, letters: {}"), ("Сто процентов. Подозреваю, ты подглядывал 🤨", "A hundred percent. I suspect you peeked 🤨"),
    ("Крепко. Так и держи 💪", "Solid. Keep it up 💪"), ("Середнячок. Но пересдача решает всё.", "Average. But a retake fixes everything."),
    ("Ну, зато есть куда расти. Пересдавай.", "Well, at least there's room to grow. Retake it."), ("🧪 Готово: {} из {}", "🧪 Done: {} of {}"),
    ("Вопрос {} из {}", "Question {} of {}"), ("Вопрос {} из {} · 🔥 {}", "Question {} of {} · 🔥 {}"),
    ("✅ Знал", "✅ Knew it"), ("❌ Не знал", "❌ Didn't know"), ("⏹ Закончить", "⏹ Finish"),
    ("🟩 Тоже подходит! Засчитала. В тетради записано иначе, смотри ниже.", "🟩 That works too! Counted. The notebook has it differently, see below."),
    ("Твой ответ: {}", "Your answer: {}"), ("🏁 Результат", "🏁 Result"), ("➡️ Дальше", "➡️ Next"), ("🎯 Только ошибки", "🎯 Mistakes only"),
    ("🔁 Пересдать", "🔁 Retake"), ("Напиши это на языке: {} {}", "Write this in: {} {}"), ("(просто отправь сообщением)", "(just send it as a message)"),
    ("🔊 Послушай голосовое и напиши то, что услышишь", "🔊 Listen to the voice message and write what you hear"),
    ("💡 Подсказка", "💡 Hint"), ("🏳️ Показать ответ", "🏳️ Show answer"), ("🤷 Не помню", "🤷 I don't remember"), ("🔊 Послушать ещё раз", "🔊 Listen again"),
    ("Вспомни перевод, потом нажми на скрытый текст и отметь, знал ли.", "Recall the translation, then tap the hidden text and mark whether you knew it."),
    ("🟩 Почти! Засчитала, но проверь написание.", "🟩 Almost! Counted, but check the spelling."), ("Ошибки:", "Mistakes:"),
    ("Ну, и что это значит?", "So, what does this mean?"), ("Как это будет на самом деле?", "How would this actually be said?"),
    ("🟩 Верно! {}", "🟩 Correct! {}"), ("🟥 Не то. {}", "🟥 Not it. {}"), ("🔥 Серия: {}", "🔥 Streak: {}"),
    ("Задание {} из {}", "Task {} of {}"), ("↩️ Назад к вопросу", "↩️ Back to the question"), ("🧠 Грамматика: готово", "🧠 Grammar: done"),
    ("Верно: {} из {}", "Correct: {} of {}"), ("🔁 Ещё раз (новые задания)", "🔁 Again (new tasks)"),
    ("(просто отправь ответ сообщением)", "(just send your answer as a message)"), ("💡 Подсказка: перевод", "💡 Hint: translation"),
    ("🏳️ Ответ ниже.", "🏳️ The answer is below."), ("🏁 Итог", "🏁 Summary"), ("💡 Перевод: {}", "💡 Translation: {}"), ("Эталон: {}", "Answer: {}"),
    ("📌 Слово из тетради: ", "📌 Word from the notebook: "), ("🟨 Почти. Засчитала, но смотри замечание.", "🟨 Almost. Counted, but see the note."),
    ("⏳ Проверяю ответ…", "⏳ Checking your answer…"), ("ИИ не смог проверить, сравни с эталоном сам.", "The AI couldn't check this, compare with the answer yourself."),
    ("Привет! Это Réka. Я твоя умная тетрадь для языков. Пиши мне любое слово, фразу, место или песню, которые встретил: на венгерском, английском, испанском, по-русски, как угодно. Я переведу и положу на нужную полку. Ничего учить и сдавать не надо.",
     "Hi! I'm Réka, your smart notebook for languages. Send me any word, phrase, place or song you come across, in any language. I'll translate it and put it on the right shelf. Nothing to study or hand in."),
    ("Секунду…", "One moment…"), ("Не получилось озвучить, попробуй позже", "Couldn't voice it, try later"),
    ("Слово каждый час: включено", "Word every hour: on"), ("Напоминания выключены", "Reminders are off"), ("🌐 На каком языке «{}»?", "🌐 Which language is “{}”?"),
    ("🕘 Последнее слово", "🕘 Last word"), ("✏️ Перевод", "✏️ Translation"), ("✏️ Слово", "✏️ Word"), ("🗑 Да, удалить", "🗑 Yes, delete"), ("🗑 Удалить слово «{}»?", "🗑 Delete the word “{}”?"), ("🎓 «{}» теперь в выученных", "🎓 “{}” is now in learned"), ("Твой ответ: {}. Правильно: {}. Слово осталось в выученных.", "Your answer: {}. Correct: {}. The word stays in learned."), ("⬅️ Назад", "⬅️ Back"), ("Сначала отметь слова", "Select some words first"),
    ("🧪 Проверить выученные · {}", "🧪 Check learned · {}"), ("🗄 Проверенные · {}", "🗄 Checked · {}"),
    ("🗄 Проверенные выученные · слов: {}", "🗄 Checked learned · words: {}"),
    ("🗄 Проверенные выученные · слов: {} · стр. {}/{}", "🗄 Checked learned · words: {} · page {}/{}"),
    ("Проверка выученных · {} из {}", "Checking learned · {} of {}"), ("✅ Верно! «{}» ушло в архив.", "✅ Correct! “{}” moved to the archive."),
    ("❌ Правильно: {}. Слово осталось в выученных.", "❌ Correct answer: {}. The word stays in learned."),
    ("🏁 Проверка окончена", "🏁 Check finished"), ("В архив: {}", "Archived: {}"), ("Остались в выученных: {}", "Still in learned: {}"),
    ("Напиши перевод: {} {}", "Write the translation: {} {}"),
    ("⏳ Составляю задания из твоих слов… Это займёт несколько секунд.", "⏳ Building tasks from your words… This takes a few seconds."),
    ("Не получилось составить задания. Попробуй ещё раз через минуту.", "Couldn't build the tasks. Try again in a minute."),
    ("перевод", "translation"), ("слово (как оно должно быть записано)", "word (as it should be written)"),
    ("↩️ Отмена", "↩️ Cancel"), ("✏️ Пришли новый {}.", "✏️ Send the new {}."), ("Сейчас: {}", "Now: {}"),
    ("Просто отправь сообщение, и оно заменит старое.", "Just send a message and it will replace the old one."),
    ("🏳️ Не знаешь, ничего страшного. Смотри ответ.", "🏳️ Don't know? No worries. See the answer."), ("🗑 Удалила.", "🗑 Deleted."),
    ("🔔 Слово из тетради", "🔔 Word from the notebook"), ("📖 Подробнее", "📖 Details"), ("🔕 Выключить", "🔕 Turn off"),
    # реплики теста
    ("Угадал. Или знал. Не будем уточнять.", "Guessed it. Or knew it. Let's not ask."), ("Вот так бы всегда.", "Always like this, please."),
    ("Подозрительно хорошо.", "Suspiciously good."), ("Принято. Продолжай, пока везёт.", "Accepted. Keep going while you're lucky."),
    ("Мозг: проснулся. Надолго ли?", "Brain: awake. For how long?"), ("Этого я от тебя не ждала. Приятно.", "I didn't expect this from you. Nice."),
    ("Верно. Я даже немного горжусь.", "Correct. I'm even a little proud."), ("Смелый выбор. Неправильный, но смелый.", "Bold choice. Wrong, but bold."),
    ("Ну… красиво мимо.", "Well… beautifully off."), ("Нет. Но уверенность была на пять.", "No. But the confidence was a five out of five."),
    ("Это было близко. Нет, не было.", "That was close. No, it wasn't."), ("Запомни это лицо ошибки.", "Remember this face of error."),
    ("Даже мой кот ответил бы лучше.", "Even my cat would answer better."), ("Я записала. Мы к этому вернёмся.", "I wrote it down. We'll come back to it."),
]
def _make_table(pairs):
    exact = {ru: t for ru, t in pairs if "{}" not in ru}
    tpl = sorted(((re.compile(re.escape(ru).replace(r"\{\}", "(.+?)"), re.S), t) for ru, t in pairs if "{}" in ru), key=lambda x: -len(x[0].pattern))
    return exact, tpl


_TABLES = {"en": _make_table(EN_UI)}
_LN_RE = re.compile(r"\b(" + "|".join(LANGNAMES_EN) + r")\b")
I18N_FILE = os.path.join(DATA_DIR, "i18n.json")


def _tr(s):
    """Строка интерфейса на язык пользователя. Сопоставляется целиком, поэтому слова пользователя не задеваются."""
    lang = getattr(_ui, "lang", "ru")
    if lang == "ru" or not isinstance(s, str) or not re.search("[А-Яа-яЁё]", s):
        return s
    exact, tpl = _TABLES.get(lang) or _TABLES["en"]
    if s in exact:
        return exact[s]
    for rx, t in tpl:
        m_ = rx.fullmatch(s)
        if m_:
            return t.format(*[_tr(g) for g in m_.groups()])
    return _LN_RE.sub(lambda m_: LANGNAMES_EN[m_.group(1)], s)


def ui_ensure(code):
    """Таблица интерфейса для языка: русский и английский встроены, остальные переводит ИИ один раз и кладёт в файл. Не вышло: английский."""
    if code in ("ru", "en") or code in _TABLES:
        return
    cache = {}
    try:
        with open(I18N_FILE, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        pass
    if code in cache:
        _TABLES[code] = _make_table([tuple(p) for p in cache[code]])
        return
    name = re.sub(r"^\W+", "", (LANGUAGES.get(code) or {}).get("name", code)).strip()
    pairs = []
    for i in range(0, len(EN_UI), 30):
        chunk = EN_UI[i:i + 30]
        d = _nb_json("Translate these app interface strings from English into " + name + ". Keep every emoji and every {} placeholder exactly as in the source "
                     "(same count, same order). Keep the tone short, friendly and a little dry. Return ONLY JSON: {\"1\": \"translation\", \"2\": ...} with the same numbers.",
                     json.dumps({str(k + 1): en for k, (ru, en) in enumerate(chunk)}, ensure_ascii=False), 4000) or {}
        for k, (ru, en) in enumerate(chunk):
            t = str(d.get(str(k + 1)) or "").strip()
            pairs.append((ru, t if t and t.count("{}") == en.count("{}") else en))
    if sum(1 for (ru, t), (_, en) in zip(pairs, EN_UI) if t != en) < len(pairs) // 3:
        return                                          # ИИ почти не ответил: остаёмся на английском и пробуем в следующий раз
    _TABLES[code] = _make_table(pairs)
    cache[code] = pairs
    try:
        with open(I18N_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception as ex:
        print(f"Не удалось сохранить i18n.json: {ex}")


def _tr_kb(kb):
    """Подписи кнопок на язык пользователя."""
    if kb is not None and getattr(_ui, "lang", "ru") != "ru":
        for row in getattr(kb, "keyboard", None) or []:
            for b in row:
                b.text = _tr(b.text)
    return kb


def _aq(call_id, text=None, **kw):
    """answer_callback_query с переводом короткого сообщения."""
    return bot.answer_callback_query(call_id, _tr(text) if text else text, **kw)


def _ui_note():
    lang = getattr(_ui, "lang", "ru")
    if lang == "ru":
        return ""
    name = re.sub(r"^\W+", "", (LANGUAGES.get(lang) or {}).get("name", "English")).strip()
    return f" Write the scenes, instructions, hints (q, tr) and explanations (ref, say) in {name}, not Russian."


def _md(s):
    return escape_markdown_v2(_tr(s))


def _plain(md):
    return re.sub(r"\\(.)", r"\1", md.replace("||", ""))


def nb_folder(e):
    return POS_FOLDER.get(e.get("pos")) or (e.get("topic") if e.get("topic") in FOLDERS else OLD_TOPIC.get(e.get("topic"))) or "Разное"


def nb_lang(e):
    return e.get("lang") or DEFAULT_LANG


def nb_sweep(chat_id, upto_mid):
    """Один раз стираем хвост старых сообщений прошлых версий (Telegram даёт удалять то, что моложе двух суток)."""
    try:
        nb = U(chat_id)["nb"]
        if nb.get("swept") or not upto_mid:
            return
        nb["swept"] = True
        keep = {e[0] for e in U(chat_id)["trail"]}
        save_course()
    except Exception:
        return

    def run():
        for mid in range(upto_mid - 1, max(0, upto_mid - 250), -1):
            if mid in keep:
                continue
            try:
                bot.delete_message(chat_id, mid)
            except Exception:
                pass
            time.sleep(0.04)
    threading.Thread(target=run, daemon=True).start()


def nb_show(chat_id, body, kb=None, header=True):
    """Единственное сообщение в чате: правим его на месте, новое шлём только если править нечего. body в MarkdownV2."""
    u = U(chat_id)
    if u.get("nb") is not None:
        u["nb"]["shown_at"] = time.time()
        _ui.lang = u["nb"].get("ui") or "ru"
    kb = _tr_kb(kb)
    full = body if (NB_IMAGE or not header) else _md(nb_header(chat_id)) + "\n\n" + body
    mine = [e for e in u["trail"] if e[2] not in ("user", "voice")]
    if mine and mine[-1][2] == "screen" and not NB_IMAGE:
        mine = []                                   # старое сообщение с картинкой: заменяем текстовым, а не правим
    if mine and "||" in body:
        # Telegram помнит открытый спойлер у сообщения даже после правки: стираем старое и шлём заново, перевод снова скрыт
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
            nb_one_left(chat_id, mid)
            others = [e[0] for e in u["trail"] if e[0] != mid]
            u["trail"] = [e for e in u["trail"] if e[0] == mid]
            _tidy_delete(chat_id, others)
            save_course()
            return
        except Exception as e:
            print(f"Не удалось поправить сообщение, шлю новое: {e}")
    try:
        sent = bot.send_message(chat_id, full, parse_mode="MarkdownV2", reply_markup=kb)
    except Exception as e:
        print(f"MarkdownV2 не принят, шлю простым текстом: {e}")
        sent = bot.send_message(chat_id, _plain(full), reply_markup=kb)
    nb_one_left(chat_id, getattr(sent, "message_id", None))


def nb_one_left(chat_id, new_mid):
    """Страховка «одно сообщение»: ведём список id экранов тетради и стираем все, кроме нового (часовые слова копились без неё)."""
    nb = U(chat_id).get("nb")
    if nb is None or not new_mid:
        return
    old = [m_ for m_ in (nb.get("mids") or []) if m_ != new_mid]
    nb["mids"] = [new_mid]
    if not nb.get("swept2"):                           # один раз стираем хвост уже накопившихся слов и старых экранов
        nb["swept2"] = True
        old += [m_ for m_ in range(new_mid - 1, max(0, new_mid - 300), -1) if m_ not in old]
        threading.Thread(target=lambda: [(_tidy_delete(chat_id, [x]), time.sleep(0.04)) for x in old], daemon=True).start()
    elif old:
        _tidy_delete(chat_id, old)
    save_course()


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
        nb["ui"], changed = "ru", True                  # у тех, кто уже пользуется тетрадью, ничего не меняется: интерфейс остаётся русским
    _ui.lang = nb.get("ui") or "ru"
    for e in nb["items"]:
        if nb_lang(e) not in nb["langs"]:
            nb["langs"].append(nb_lang(e))
            changed = True
    u["tidy"] = True
    if u.get("next_btn"):
        u["next_btn"], changed = False, True       # кнопки «Дальше» в тетради нет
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
    toks = re.findall(r"\w+", out["hu"])
    if len(toks) >= 2 and out["pos"] in ("verb", "noun", "adj", "adv", "function", "other"):
        out["pos"] = "phrase"
    elif len(toks) == 1 and out["lang"] == DEFAULT_LANG and toks[0].lower().endswith("ni") and len(toks[0]) > 4 and out["pos"] in ("other", "phrase"):
        out["pos"] = "verb"
    return out


def nb_analyze(text, prefer=None, force=None, recheck=None, skip=0):
    """Разбор записи через ИИ. Причина неудачи запоминается, чтобы её было видно в карточке."""
    if not client:
        _nb_err["msg"] = "боту не передан ключ GROQ_API_KEY (или не установлена библиотека groq)"
        return None
    sysmsg = NB_PROMPT
    if force:
        sysmsg += (f" ВАЖНО: пользователь сам указал, что текст на языке «{force}». Не определяй язык заново: lang = {force}. "
                   f"Исправь пропущенные диакритические знаки (например so → só) и переведи на русский.")
    elif prefer:
        sysmsg += (f" Если слово написано латиницей и может быть словом нескольких языков (например so, hat, van), "
                   f"считай его словом языка «{prefer}», если оно там существует; пропущенные диакритики исправь (so → só).")
    if recheck:
        sysmsg += (f" ВАЖНО: пользователь сомневается в переводе «{recheck}». Проверь внимательно и дай самый точный и частотный перевод; "
                   f"если слово бывает разными частями речи, напиши каждую отдельно с пометкой: «гл. …; сущ. …»; "
                   f"внутри части речи перечисли до трёх главных значений через запятую, главное первым.")
    msgs = [{"role": "system", "content": sysmsg}, {"role": "user", "content": text[:300]}]
    models = list(NB_MODELS)
    if skip and models:
        skip %= len(models)
        models = models[skip:] + models[:skip]
    for model in models:
        for kw in ({"response_format": {"type": "json_object"}}, {}):
            kw = dict(kw)
            if model.startswith("openai/gpt-oss"):
                kw["extra_body"] = {"reasoning_effort": "medium" if len(text.split()) >= 2 else "low"}   # фразы и идиомы требуют больше раздумий
            try:
                done = client.chat.completions.create(model=model, temperature=0.2, max_tokens=2500, messages=msgs, **kw)
                d = nb_parse(done.choices[0].message.content)
                if d is not None:
                    if force:
                        d["lang"] = force
                    _nb_err["msg"] = ""
                    return d
                _nb_err["msg"] = "ИИ ответил не в том формате"
            except Exception as e:
                _nb_err["msg"] = f"{model}: {str(e)[:110]}"
                print(f"Groq error ({model}): {e}")
    return None


NB_FORMS_PROMPT = (
    "Ты помощник по языкам для русскоговорящего. Для слова или фразы на языке «{lang}» дай 4-6 РАЗНЫХ вариаций употребления. "
    "Если у слова есть настоящие формы, дай их (например have to: has to, had to, will have to), и добавь короткие естественные фразы с ним. "
    "Если слово не изменяется (устойчивое сочетание, наречие, прилагательное), дай только короткие примеры предложений с ним. "
    "Правила: у каждой вариации свой текст, ничего не повторяй; не пиши в скобках названия грамматических форм (plural, past perfect и т.п.); "
    "не выдумывай несуществующих форм; перевод должен точно соответствовать именно этой вариации. "
    'Верни ТОЛЬКО JSON: {{"forms":[{{"t":"вариация","ru":"перевод"}}]}}.'
)
_FORM_LABEL = re.compile(r"\((?:[^)]*\b)?(plural|singular|past|present|future|perfect|continuous|passive|gerund|participle|infinitive|"
                         r"множ|един|прош|наст|буд|страдат)[^)]*\)", re.I)


def nb_parse_forms(raw, base=""):
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    out, seen = [], {_nb_norm(base)} if base else set()
    for f in (d.get("forms") if isinstance(d, dict) else None) or []:
        if not isinstance(f, dict):
            continue
        t = str(f.get("t") or "").strip()
        ru = str(f.get("ru") or "").strip()
        if not t or _FORM_LABEL.search(t) or _nb_norm(t) in seen:
            continue
        seen.add(_nb_norm(t))
        out.append({"t": t[:80], "ru": ru[:80]})
    return out[:6] or None


def nb_forms(e):
    """Вариации слова: берём из записи, а если их ещё нет, просим ИИ и запоминаем."""
    if e.get("forms") and e.get("fv") == 2:
        return e["forms"]
    if not client:
        return []
    msgs = [{"role": "system", "content": NB_FORMS_PROMPT.format(lang=nb_lang(e))}, {"role": "user", "content": e["hu"][:120]}]
    for model in NB_MODELS:
        for kw in ({"response_format": {"type": "json_object"}}, {}):
            kw = dict(kw)
            if model.startswith("openai/gpt-oss"):
                kw["extra_body"] = {"reasoning_effort": "low"}
            try:
                done = client.chat.completions.create(model=model, temperature=0.3, max_tokens=900, messages=msgs, **kw)
                forms = nb_parse_forms(done.choices[0].message.content, e["hu"])
                if forms:
                    e["forms"], e["fv"] = forms, 2
                    save_course()
                    return forms
            except Exception as ex:
                print(f"Groq forms error ({model}): {ex}")
    return []


def nb_detail_view(uid, eid, li=-1, page=0):
    nb = nb_user(uid)
    e = next((x for x in nb["items"] if x["id"] == eid), None)
    if not e:
        return nb_home_view(uid)
    forms = nb_forms(e)
    lines = [_md(f"{nb_flag(nb_lang(e))} {nb_lang(e)}" + (" · ⭐ актуальное" if e.get("hot") else "")), "", "*" + _md(e["hu"]) + "*"]
    lines.append(nb_ru_md(e["ru"]) if e["ru"] else _md("…"))
    if forms:
        lines += ["", _md("Варианты:")] + [f"• {_md(f['t'])} — " + (f"||{_md(f['ru'])}||" if f["ru"] else "…") for f in forms]
    else:
        lines += ["", _md("Варианты пока не загрузились, нажми «📖 Обновить».")]
    if e.get("note"):
        lines += ["", "💡 ||" + _md(e["note"]) + "||"]
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🔊 Слово", callback_data=f"nb:au:{eid}"),
           InlineKeyboardButton("🔊 Варианты", callback_data=f"nb:av:{eid}") if forms else InlineKeyboardButton("📖 Обновить", callback_data=f"nb:o:{eid}:{li}:{page}"))
    kb.row(InlineKeyboardButton("🔍 Перепроверить", callback_data=f"nb:rc:{eid}"),
           InlineKeyboardButton("🌐 Не тот язык", callback_data=f"nb:lg:{eid}"))
    kb.row(InlineKeyboardButton("✏️ Изменить перевод", callback_data=f"nb:ed:{eid}:ru:{li}:{page}"),
           InlineKeyboardButton("✏️ Изменить слово", callback_data=f"nb:ed:{eid}:hu:{li}:{page}"))
    if e.get("learned"):
        kb.row(InlineKeyboardButton("↩️ Вернуть в тетрадь", callback_data=f"nb:lu:{eid}:{page}"))
    else:
        kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lm:{eid}:{li}:{page}"), nb_hot_btn(e, f"d:{li}:{page}"))
    kb.row(InlineKeyboardButton("🗑 Удалить", callback_data=f"nb:d:{eid}"))
    if li == -2:
        kb.row(InlineKeyboardButton("⬅️ К выученным", callback_data=f"nb:lr:{page}"))
    elif li == -4:
        kb.row(InlineKeyboardButton("⬅️ Назад", callback_data=f"nb:ar:{page}"))
    elif li == -3:
        state = nb.get("feed") or {}
        feed_li = nb.get("langs", []).index(state.get("lang")) if state.get("lang") in nb.get("langs", []) else 0
        kb.row(InlineKeyboardButton("⬅️ К ленте", callback_data=f"nb:fd:{feed_li}:{state.get('mode', 'new')}:{page}"))
    else:
        kb.row(InlineKeyboardButton("⬅️ К списку" if li >= 0 else "📚 Тетрадь", callback_data=f"nb:ln:{li}:{page}" if li >= 0 else "nb:f"))
    return "\n".join(lines)[:3800], kb


def nb_fallback(text):
    """Без ИИ: слово из ходового списка разбираем сами."""
    w = _nb_norm(text)
    if w in CORE:
        return {"lang": DEFAULT_LANG, "pos": "other", "hu": text.strip(), "ru": CORE[w], "note": ""}
    return None


def nb_add_one(uid, text):
    """Возвращает запись (при повторе помечена dup) или None."""
    nb = nb_user(uid)
    text = text.strip()
    d = nb_analyze(text, prefer=nb.get("pref") or DEFAULT_LANG) or nb_fallback(text)
    if d and d.get("hu"):
        for old in nb["items"]:
            if _nb_norm(old["hu"]) == _nb_norm(d["hu"]) and nb_lang(old) == d["lang"]:
                if old.get("learned"):                 # выученное написали снова: возвращаем в тетрадь
                    old.pop("learned", None)
                    old.pop("learned_ts", None)
                    old.pop("archived", None)
                    save_course()
                return dict(old, dup=True)
    pending = d is None
    if d is None:
        d = {"lang": DEFAULT_LANG, "pos": "other", "hu": text, "ru": "", "note": ""}
    if d["pos"] == "other" and not d["hu"]:
        return None
    e = {"id": nb["next_id"], "lang": d["lang"], "pos": d["pos"], "hu": d["hu"] or text, "ru": d["ru"], "note": d["note"],
         "pending": pending, "v": 3, "tries": 0, "src": text, "ts": budapest_now().isoformat()}
    nb["next_id"] += 1
    nb["items"].append(e)
    if e["lang"] not in nb["langs"]:
        nb["langs"].append(e["lang"])
    save_course()
    return e


def nb_act(nb):
    """Записи, которые ещё учим: выученные лежат в отдельной папке."""
    return [e for e in nb.get("items", []) if not e.get("learned")]


def nb_hot_btn(e, where):
    """⭐ «Актуальное»: слово, которое забывается или сложное. Его в первую очередь берут тесты и слово часа."""
    return InlineKeyboardButton("⭐ Убрать из актуальных" if e.get("hot") else "⭐ В актуальные", callback_data=f"nb:hot:{e['id']}:{where}")


def nb_lbl(e):
    return ("⭐ " if e.get("hot") else "") + e["hu"]


def nb_learned_btn(nb):
    done = len(nb.get("items", [])) - len(nb_act(nb))
    n = len(nb_waiting(nb))
    return InlineKeyboardButton(f"🎓 Выученные · {n}", callback_data="nb:lr:0") if done else None


def nb_waiting(nb):
    """Выученные, ещё не проверенные."""
    return [e for e in nb.get("items", []) if e.get("learned") and not e.get("archived")]


def nb_archived(nb):
    """Архив: выученные и проверенные."""
    return [e for e in nb.get("items", []) if e.get("learned") and e.get("archived")]


def nb_header(uid):
    nb = U(uid).get("nb") or {}
    return f"📚 Тетрадь Réka · записей: {len(nb_act(nb))}"


def nb_markup(entry_id=None, hot=False):
    kb = InlineKeyboardMarkup()
    if entry_id:
        kb.row(InlineKeyboardButton("📖 Варианты", callback_data=f"nb:o:{entry_id}:-1:0"),
               InlineKeyboardButton("🔊 Послушать", callback_data=f"nb:au:{entry_id}"))
        kb.row(InlineKeyboardButton("🔍 Перепроверить", callback_data=f"nb:rc:{entry_id}"),
               InlineKeyboardButton("🌐 Не тот язык", callback_data=f"nb:lg:{entry_id}"))
        kb.row(InlineKeyboardButton("✏️ Изменить перевод", callback_data=f"nb:ed:{entry_id}:ru:-1:0"),
               InlineKeyboardButton("✏️ Изменить слово", callback_data=f"nb:ed:{entry_id}:hu:-1:0"))
        kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lm:{entry_id}:-1:0"),
               nb_hot_btn({"id": entry_id, "hot": hot}, "c"))
    kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    if entry_id:
        kb.row(InlineKeyboardButton("🗑 Удалить", callback_data=f"nb:d:{entry_id}"))
    return kb


def nb_line(e):
    return f"• {_md(e['hu'])} — " + (f"||{_md(e['ru'])}||" if e["ru"] else "…")


_POS_MARK = re.compile(r";\s*(?=(?:гл|сущ|прил|нареч|предл|союз|межд|мест|числ)\.)")


def nb_ru_md(ru):
    """Перевод под спойлером; если у слова несколько частей речи, каждая на своей строке."""
    parts = _POS_MARK.split(ru or "")
    return "\n".join(f"||{_md(p.strip())}||" for p in parts if p.strip())


def nb_card(e):
    lines = [_md(("📝 Уже есть в тетради" if e.get("dup") else "📝 Записала") + f" · {nb_flag(nb_lang(e))} {nb_lang(e)}"), "", _md(e["hu"])]
    if e["ru"]:
        lines.append(nb_ru_md(e["ru"]))
    else:
        lines.append(_md("⚠️ Перевести не вышло: " + (_nb_err["msg"] or "ИИ не ответил") + ". Запись сохранена, попробую ещё раз."))
    if e["note"]:
        lines += ["", "💡 ||" + _md(e["note"]) + "||"]
    return "\n".join(lines)


def nb_add(uid, chat_id, text, mid=None):
    nb_user(uid)
    nb_sweep(chat_id, mid)
    nb_fill_pending(uid, 2)
    parts = [p.strip() for p in re.split(r"[\n]+", text) if p.strip()][:8]
    done = [e for e in (nb_add_one(uid, p) for p in parts) if e]
    if not done:
        nb_show(chat_id, _md("Не поняла, что тут сохранить. Пришли слово, фразу, место или песню, на любом языке."), nb_markup())
        return
    if len(done) == 1:
        nb_show(chat_id, nb_card(done[0]), nb_markup(done[0]["id"], done[0].get("hot")))
        return
    lines = [_md(f"📝 Записала {len(done)}:")] + [nb_line(e) for e in done]
    nb_show(chat_id, "\n".join(lines), nb_markup())


def nb_ui_btn():
    return InlineKeyboardButton("🌐 Language / Язык", callback_data="nb:ul")


def nb_lang_pick_view(first=False):
    """Выбор языка интерфейса. При первом запуске текст на английском."""
    kb = InlineKeyboardMarkup()
    codes = list(LANGUAGES)
    for i in range(0, len(codes), 2):
        kb.row(*[InlineKeyboardButton(LANGUAGES[c]["name"], callback_data=f"nb:uc:{c}") for c in codes[i:i + 2]])
    return "🌐 Choose your interface language", kb


def nb_push_btn(nb):
    on = nb.get("push") is not False
    return InlineKeyboardButton("🔔 Слово каждый час: вкл" if on else "🔕 Слово каждый час: выкл", callback_data="nb:pz")


def nb_home_view(uid):
    nb = nb_user(uid)
    act = nb_act(nb)
    langs = [l for l in nb["langs"] if any(nb_lang(e) == l for e in act)]
    if not act:
        kb0 = InlineKeyboardMarkup()
        lb = nb_learned_btn(nb)
        if lb:
            kb0.row(lb)
        kb0.row(nb_ui_btn())
        return _md("📚 Тетрадь пока пустая. Напиши мне любое слово, фразу, место или песню на любом языке, и я положу её на нужную полку."), kb0
    if len(langs) == 1:
        return nb_feed_view(uid, nb["langs"].index(langs[0]))
    kb = InlineKeyboardMarkup()
    for l in langs:
        n = len([e for e in act if nb_lang(e) == l])
        kb.row(InlineKeyboardButton(f"{nb_flag(l)} {l} · {n}", callback_data=f"nb:l:{nb['langs'].index(l)}"))
    kb.row(InlineKeyboardButton("🧪 Тест", callback_data="nb:s:-1:-1"))
    kb.row(InlineKeyboardButton("🕘 Последнее слово", callback_data="nb:last"))
    lb = nb_learned_btn(nb)
    if lb:
        kb.row(lb)
    kb.row(nb_push_btn(nb))
    kb.row(nb_ui_btn())
    return _md("📚 Твоя тетрадь. Выбери язык."), kb


def nb_list_view(uid, li, page=0, delete=False, single=False):
    """Все слова языка: каждое слово своей кнопкой, новые сверху. Нажал слово: перевод, варианты и озвучка."""
    nb = nb_user(uid)
    lang = nb["langs"][li] if 0 <= li < len(nb["langs"]) else DEFAULT_LANG
    items = [e for e in reversed(nb_act(nb)) if nb_lang(e) == lang]
    pages = max(1, math.ceil(len(items) / PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE:(page + 1) * PAGE]
    head = f"{nb_flag(lang)} {lang} · слов: {len(items)}" + (f" · стр. {page + 1}/{pages}" if pages > 1 else "")
    hint = "Нажми слово, чтобы удалить." if delete else "Нажми слово: перевод, варианты и озвучка."
    text = _md(head) + ("\n" + _md(hint) if chunk else "")
    kb = InlineKeyboardMarkup()
    row = []
    for e in chunk:
        label = (("🗑 " if delete else "") + nb_lbl(e))[:40]
        cb = f"nb:ly:{e['id']}:{li}:{page}" if delete else f"nb:o:{e['id']}:{li}:{page}"
        btn = InlineKeyboardButton(label, callback_data=cb)
        if len(label) <= 18:
            row.append(btn)
            if len(row) == 2:
                kb.row(*row)
                row = []
        else:
            if row:
                kb.row(*row)
                row = []
            kb.row(btn)
    if row:
        kb.row(*row)
    if delete:
        kb.row(InlineKeyboardButton("✅ Готово", callback_data=f"nb:ln:{li}:{page}"))
        return text, kb
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"nb:ln:{li}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"nb:ln:{li}:{page + 1}"))
    if nav:
        kb.row(*nav)
    if chunk:
        kb.row(InlineKeyboardButton("🧪 Тест", callback_data=f"nb:s:{li}:-1"),
               InlineKeyboardButton("🗑 Удалить", callback_data=f"nb:lz:{li}:{page}"))
    lb = nb_learned_btn(nb)
    if lb:
        kb.row(lb)
    if not single and len(nb["langs"]) > 1:
        kb.row(InlineKeyboardButton("⬅️ Языки", callback_data="nb:f"))
    kb.row(nb_push_btn(nb))
    kb.row(nb_ui_btn())
    return text, kb


def nb_feed_items(nb, lang, mode):
    """Слова для ленты: новые — по дате добавления, случайные — один перемешанный проход."""
    items = [e for e in nb_act(nb) if nb_lang(e) == lang]
    if mode == "mix":
        orders = nb.setdefault("feed_orders", {})
        key = lang
        ids = [e["id"] for e in items]
        saved = orders.get(key) or []
        # Если состав тетради изменился, создаём новый перемешанный проход.
        if len(saved) != len(ids) or set(saved) != set(ids):
            saved = ids[:]
            random.shuffle(saved)
            orders[key] = saved
            save_course()
        by_id = {e["id"]: e for e in items}
        return [by_id[i] for i in saved if i in by_id]
    return sorted(items, key=lambda e: (e.get("ts") or "", int(e.get("id", 0))), reverse=True)


def nb_feed_view(uid, li, mode=None, index=None):
    """Основной режим тетради: одна карточка слова за раз, без автоматического повтора."""
    nb = nb_user(uid)
    if not (0 <= li < len(nb.get("langs", []))):
        return nb_home_view(uid)
    lang = nb["langs"][li]
    state = nb.get("feed") or {}
    if mode not in ("new", "mix"):
        mode = state.get("mode") if state.get("lang") == lang else "new"
    if mode not in ("new", "mix"):
        mode = "new"
    if index is None:
        index = state.get("index", 0) if state.get("lang") == lang and state.get("mode") == mode else 0
    items = nb_feed_items(nb, lang, mode)
    index = max(0, int(index))
    nb["feed"] = {"lang": lang, "mode": mode, "index": index}
    save_course()

    mode_label = "🆕 По новизне" if mode == "new" else "🔀 Случайные"
    total = len(items)
    if not total:
        text = _md(f"{nb_flag(lang)} {lang}\n\nВ этой полке пока нет активных слов.")
        kb = InlineKeyboardMarkup()
        kb.row(InlineKeyboardButton("⬅️ К языкам", callback_data="nb:f"))
        return text, kb

    if index >= total:
        text = _md(f"{nb_flag(lang)} {lang} · {mode_label}\n\n🎉 Ты просмотрел все {total} слов без повторений.")
        kb = InlineKeyboardMarkup()
        if mode == "new":
            kb.row(InlineKeyboardButton("⏮ К самым новым", callback_data=f"nb:fd:{li}:new:0"))
        else:
            kb.row(InlineKeyboardButton("🔀 Перемешать заново", callback_data=f"nb:fr:{li}"))
        kb.row(InlineKeyboardButton("🆕 По новизне", callback_data=f"nb:fd:{li}:new:0"),
               InlineKeyboardButton("🔀 Случайные", callback_data=f"nb:fd:{li}:mix:0"))
        kb.row(InlineKeyboardButton("🧪 Тест", callback_data=f"nb:s:{li}:-1"),
               InlineKeyboardButton("⬅️ К языкам", callback_data="nb:f"))
        return text, kb

    e = items[index]
    lines = [
        "*" + _md(e.get("hu") or "") + "*",
        nb_ru_md(e.get("ru") or "") if e.get("ru") else _md("Перевод пока не добавлен."),
    ]
    if e.get("note"):
        lines += ["", "💡 ||" + _md(e["note"]) + "||"]
    text = "\n".join(lines)
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("Следующее слово →", callback_data=f"nb:fd:{li}:{mode}:{index + 1}"))
    kb.row(InlineKeyboardButton("☰ Меню", callback_data=f"nb:fm:{li}:{mode}:{index}"))
    return text, kb


def nb_last_view(uid):
    """Самая последняя добавленная запись (номера идут по порядку добавления)."""
    nb = nb_user(uid)
    if not nb["items"]:
        return nb_home_view(uid)
    return nb_detail_view(uid, max(e["id"] for e in nb["items"]))


def nb_learned_view(uid, page=0, archive=False, delete=False):
    """Папка выученных слов (или архив проверенных): нажал слово, увидел перевод и кнопку «Вернуть в тетрадь»."""
    nb = nb_user(uid)
    items = list(reversed(nb_archived(nb) if archive else nb_waiting(nb)))
    pages = max(1, math.ceil(len(items) / PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE:(page + 1) * PAGE]
    title = "🗄 Проверенные выученные" if archive else "🎓 Выучено"
    li, nav_cb = (-4, "ar") if archive else (-2, "lr")
    head = f"{title} · слов: {len(items)}" + (f" · стр. {page + 1}/{pages}" if pages > 1 else "")
    hint = "Нажми слово: перевод и кнопка «↩️ Вернуть в тетрадь»." if chunk else "Пока пусто. Нажми «🎓 Я выучил» у слова, и оно переедет сюда."
    if delete and chunk:
        hint = "Нажми слово, чтобы удалить."
    text = _md(head) + "\n" + _md(hint)
    kb = InlineKeyboardMarkup()
    row = []
    for e in chunk:
        label = f"{nb_flag(nb_lang(e))} {e['hu']}"[:40]
        if delete:
            label = f"🗑 {e['hu']}"[:40]
        btn = InlineKeyboardButton(label, callback_data=f"nb:vy:{e['id']}:{int(archive)}:{page}" if delete else f"nb:o:{e['id']}:{li}:{page}")
        if len(label) <= 18:
            row.append(btn)
            if len(row) == 2:
                kb.row(*row)
                row = []
        else:
            if row:
                kb.row(*row)
                row = []
            kb.row(btn)
    if row:
        kb.row(*row)
    if delete and chunk:
        nav_cb = f"vz:{int(archive)}"
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"nb:{nav_cb}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"nb:{nav_cb}:{page + 1}"))
    if nav:
        kb.row(*nav)
    if delete and chunk:
        kb.row(InlineKeyboardButton("✅ Готово", callback_data=f"nb:{'ar' if archive else 'lr'}:{page}"))
        return text, kb
    if chunk:
        kb.row(InlineKeyboardButton("🗑 Удалить слова", callback_data=f"nb:vz:{int(archive)}:{page}"))
    if archive:
        kb.row(InlineKeyboardButton("⬅️ К выученным", callback_data="nb:lr:0"))
    else:
        n = len([e for e in items if e.get("ru")])
        if n:
            kb.row(InlineKeyboardButton(f"🧪 Проверить выученные · {n}", callback_data="nb:qs"))
        m = len(nb_archived(nb))
        if m:
            kb.row(InlineKeyboardButton(f"🗄 Проверенные · {m}", callback_data="nb:ar:0"))
    kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
    return text, kb


def nb_lang_view(uid, li, single=False):
    nb = nb_user(uid)
    lang = nb["langs"][li] if 0 <= li < len(nb["langs"]) else DEFAULT_LANG
    cnt = {}
    for e in nb["items"]:
        if nb_lang(e) == lang:
            cnt[nb_folder(e)] = cnt.get(nb_folder(e), 0) + 1
    kb = InlineKeyboardMarkup()
    row = []
    for fi, f in enumerate(FOLDERS):
        if cnt.get(f):
            row.append(InlineKeyboardButton(f"{f} · {cnt[f]}", callback_data=f"nb:t:{li}:{fi}:0"))
            if len(row) == 2:
                kb.row(*row)
                row = []
    if row:
        kb.row(*row)
    kb.row(InlineKeyboardButton("🧪 Тест", callback_data=f"nb:s:{li}:-1"))
    if not single:
        kb.row(InlineKeyboardButton("⬅️ Языки", callback_data="nb:f"))
    head = f"{nb_flag(lang)} {lang}. Пиши любое слово или фразу, я положу на нужную полку." if single else f"{nb_flag(lang)} {lang}"
    return _md(head), kb


PAGE = 10


def nb_topic_view(uid, li, fi, page, delete=False, listen=False):
    nb = nb_user(uid)
    lang = nb["langs"][li] if 0 <= li < len(nb["langs"]) else DEFAULT_LANG
    f = FOLDERS[fi] if 0 <= fi < len(FOLDERS) else "Разное"
    items = [e for e in nb["items"] if nb_lang(e) == lang and nb_folder(e) == f]
    pages = max(1, math.ceil(len(items) / PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE:(page + 1) * PAGE]
    title = f"📁 {f} · {nb_flag(lang)} {lang} ({len(items)})" + ("\nНажми на слово, чтобы удалить." if delete else "\nНажми на слово, чтобы послушать." if listen else "")
    lines = [_md(title), ""] + [nb_line(e) for e in chunk]
    kb = InlineKeyboardMarkup()
    if listen:
        for e in chunk:
            kb.row(InlineKeyboardButton(f"🔊 {e['hu']}"[:60], callback_data=f"nb:au:{e['id']}"))
        kb.row(InlineKeyboardButton("✅ Готово", callback_data=f"nb:t:{li}:{fi}:{page}"))
        return "\n".join(lines)[:3500], kb
    if delete:
        for e in chunk:
            kb.row(InlineKeyboardButton(f"🗑 {e['hu']}"[:60], callback_data=f"nb:y:{e['id']}:{li}:{fi}:{page}"))
        kb.row(InlineKeyboardButton("✅ Готово", callback_data=f"nb:t:{li}:{fi}:{page}"))
        return "\n".join(lines)[:3500], kb
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"nb:t:{li}:{fi}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"nb:t:{li}:{fi}:{page + 1}"))
    if chunk:
        row = []
        for e in chunk:
            row.append(InlineKeyboardButton(f"🔊 {e['hu']}"[:30], callback_data=f"nb:au:{e['id']}"))
            if len(row) == 2:
                kb.row(*row)
                row = []
        if row:
            kb.row(*row)
    if nav:
        kb.row(*nav)
    if chunk:
        kb.row(InlineKeyboardButton("🧪 Тест", callback_data=f"nb:s:{li}:{fi}"),
               InlineKeyboardButton("🗑 Удалить слова", callback_data=f"nb:z:{li}:{fi}:{page}"))
    kb.row(InlineKeyboardButton("📚 Назад", callback_data=f"nb:l:{li}" if len(nb["langs"]) > 1 else "nb:f"))
    return "\n".join(lines)[:3500], kb



# ---------------------------------------------------------------- тест по выбранным словам
def nb_pool(nb, li, fi):
    """Слова, из которых можно выбирать: у которых есть перевод; в рамках языка и полки, если они заданы."""
    lang = nb["langs"][li] if 0 <= li < len(nb["langs"]) else None
    out = []
    for e in nb_act(nb):
        if not e.get("ru"):
            continue
        if lang and nb_lang(e) != lang:
            continue
        if fi >= 0 and nb_folder(e) != FOLDERS[fi]:
            continue
        out.append(e)
    return out


def nb_test_lang_view(uid):
    """Перед выбором слов для теста: какой язык. Слова разных языков вперемешку никому не нужны."""
    nb = nb_user(uid)
    act = [e for e in nb_act(nb) if e.get("ru")]
    kb = InlineKeyboardMarkup()
    for l in nb["langs"]:
        n = len([e for e in act if nb_lang(e) == l])
        if n:
            kb.row(InlineKeyboardButton(f"{nb_flag(l)} {l} · {n}", callback_data=f"nb:s:{nb['langs'].index(l)}:-1"))
    kb.row(InlineKeyboardButton(f"🌍 Все языки · {len(act)}", callback_data="nb:s:-2:-1"))
    kb.row(InlineKeyboardButton("📚 Назад", callback_data="nb:f"))
    return _md("🧪 Тест: на каком языке?"), kb


def nb_select_view(uid, li, fi, page):
    nb = nb_user(uid)
    pool = nb_pool(nb, li, fi)
    sel = set(nb.get("tsel") or [])
    pages = max(1, math.ceil(len(pool) / PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = pool[page * PAGE:(page + 1) * PAGE]
    k = len(sel & {e["id"] for e in pool})
    scope = "все языки"
    if 0 <= li < len(nb["langs"]):
        scope = f"{nb_flag(nb['langs'][li])} {nb['langs'][li]}" + (f" · {FOLDERS[fi]}" if fi >= 0 else "")
    lines = [_md(f"🧪 Тест: выбери слова ({scope})"), _md(f"Выбрано: {k} из {len(pool)}. Нажимай на слова, чтобы отметить."), ""]
    if not pool:
        lines.append(_md("Тут пока нет слов с переводом."))
    kb = InlineKeyboardMarkup()
    for e in chunk:
        mark = "☑️" if e["id"] in sel else "⬜"
        kb.row(InlineKeyboardButton(f"{mark} {nb_flag(nb_lang(e))} {nb_lbl(e)}"[:60], callback_data=f"nb:c:{e['id']}:{li}:{fi}:{page}"))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"nb:p:{li}:{fi}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"nb:p:{li}:{fi}:{page + 1}"))
    if nav:
        kb.row(*nav)
    if pool:
        kb.row(InlineKeyboardButton("☑️ Все", callback_data=f"nb:a:{li}:{fi}:{page}"),
               InlineKeyboardButton("⬜ Сбросить", callback_data=f"nb:n:{li}:{fi}:{page}"))
        if any(e.get("hot") for e in pool):
            kb.row(InlineKeyboardButton("⭐ Только актуальные", callback_data=f"nb:ah:{li}:{fi}:{page}"))
    mode = nb.get("tmode") or "type"
    kb.row(InlineKeyboardButton("Режим: ✍️ печатать ответ" if mode == "type" else "Режим: 🔘 варианты ответа", callback_data=f"nb:tm:{li}:{fi}:{page}"))
    if k:
        kb.row(InlineKeyboardButton(f"▶️ Начать тест ({k})", callback_data=f"nb:go:{li}:{fi}"))
        kb.row(InlineKeyboardButton("🧠 Грамматика: слова во временах", callback_data=f"nb:gg:{li}:{fi}"))
    kb.row(InlineKeyboardButton("📚 Назад", callback_data="nb:f" if li < 0 else f"nb:l:{li}"))
    return "\n".join(lines)[:3500], kb


RIGHT_SAY = ["Угадал. Или знал. Не будем уточнять.", "Вот так бы всегда.", "Подозрительно хорошо.",
             "Принято. Продолжай, пока везёт.", "Мозг: проснулся. Надолго ли?", "Этого я от тебя не ждала. Приятно.",
             "Верно. Я даже немного горжусь."]
WRONG_SAY = ["Смелый выбор. Неправильный, но смелый.", "Ну… красиво мимо.", "Нет. Но уверенность была на пять.",
             "Это было близко. Нет, не было.", "Запомни это лицо ошибки.", "Даже мой кот ответил бы лучше.",
             "Я записала. Мы к этому вернёмся."]
OPT_ICONS = ["🟦", "🟥", "🟨", "🟩"]


def _acc(x):
    return "".join(c for c in unicodedata.normalize("NFD", x) if unicodedata.category(c) != "Mn")


def _nrm(x):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", (x or "").lower())).strip()


def _lev(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def nb_check(ans, target):
    """ok: точно; almost: верно, но с мелкой ошибкой (ударения, одна буква); bad: неверно."""
    a, t = _nrm(ans), _nrm(target)
    if not a:
        return "bad"
    if a == t:
        return "ok"
    aa, ta = _acc(a), _acc(t)
    if aa == ta:
        return "almost"
    d = _lev(aa, ta)
    if (len(ta) >= 5 and d == 1) or (len(ta) >= 12 and d == 2):
        return "almost"
    return "bad"


def nb_diff(ans, target):
    """Где именно ошибка: «stuf → stuff», «➖ лишнее слово», «➕ пропущенное слово». Без слов интерфейса, чтобы не зависеть от языка."""
    import difflib
    aw, tw = ans.split(), target.split()
    sm = difflib.SequenceMatcher(None, [_nrm(w) for w in aw], [_nrm(w) for w in tw])
    out = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "replace":
            out.append(f"{' '.join(aw[i1:i2])} → {' '.join(tw[j1:j2])}")
        elif op == "delete":
            out.append("➖ " + " ".join(aw[i1:i2]))
        elif op == "insert":
            out.append("➕ " + " ".join(tw[j1:j2]))
    return out


def nb_hint(target, level):
    out = []
    for w in target.split():
        shown = 0 if level <= 0 else 1 if level == 1 else max(1, (len(w) + 1) // 2)
        out.append(w[:shown] + "_" * (len(w) - shown))
    return " ".join(out)


def nb_distractors(nb, e, direction, correct, k=3):
    """Похожие по смыслу и форме неправильные варианты: того же языка и типа, с общими словами и близкой длины."""
    side = (lambda x: x["ru"]) if direction == "hu" else (lambda x: x["hu"])
    toks = lambda x: set(re.findall(r"\w+", x.lower()))
    wc, qm = len(correct.split()), correct.rstrip().endswith("?")
    cands = [x for x in nb["items"] if x["id"] != e["id"] and nb_lang(x) == nb_lang(e) and x.get("ru") and side(x) != correct
             and abs(len(side(x).split()) - wc) <= 1 and side(x).rstrip().endswith("?") == qm]     # того же размера и вида, иначе верный вариант виден сразу

    def score(x):
        sc = 2 if x.get("pos") == e.get("pos") else 0
        sc += 3 * len(toks(side(x)) & toks(correct))
        sc -= abs(len(side(x)) - len(correct)) / 10
        return sc + random.random()

    out = []
    for x in sorted(cands, key=score, reverse=True)[:8]:
        if side(x) not in out:
            out.append(side(x))
    random.shuffle(out)
    return out[:k]


def nb_test_start(uid, ids):
    nb = nb_user(uid)
    ids = list(ids)
    random.shuffle(ids)
    hot = {e["id"] for e in nb["items"] if e.get("hot")}
    ids.sort(key=lambda i: i not in hot)               # актуальные слова идут первыми
    nb["test"] = {"ids": ids, "all": list(ids), "i": 0, "ok": [], "bad": [], "marks": [], "streak": 0, "mode": nb.get("tmode") or "type"}
    save_course()


def nb_bar(t):
    n = len(t["ids"])
    marks = t.get("marks") or []
    if n <= 12:
        return "".join(marks) + "⬜" * (n - len(marks))
    done = round(10 * len(marks) / n)
    return "🟩" * done + "⬜" * (10 - done)


def nb_widen_ru(e):
    """Один раз дополняет перевод главными значениями (по три на часть речи), чтобы вопрос не сужал слово до одного смысла."""
    if e.get("mv") or len(e["hu"].split()) > 3:
        return
    e["mv"] = 1
    try:
        d = nb_analyze(e.get("src") or e["hu"], force=nb_lang(e), recheck=e.get("ru") or "?")
    except Exception as ex:
        print(f"widen: {ex}")
        return
    if d and d.get("ru") and len(d["ru"]) >= len(e.get("ru") or ""):
        e["ru"] = d["ru"]
        e.pop("forms", None)


def nb_test_view(uid):
    nb = nb_user(uid)
    t = nb.get("test")
    byid = {e["id"]: e for e in nb["items"]}
    fb = t.get("fb") if t else None
    if fb:
        fe = byid.get(fb["id"])
        last = t["i"] >= len(t["ids"])
        lines = [_md(nb_bar(t)), ""]
        if fb["right"] and fb.get("kind") == "synonym":
            lines.append(_md("🟩 Тоже подходит! Засчитала. В тетради записано иначе, смотри ниже."))
        elif fb["right"] and fb.get("kind") == "almost":
            lines.append(_md("🟩 Почти! Засчитала, но проверь написание."))
        elif fb["right"]:
            lines.append(_md("🟩 Верно! " + fb["say"]))
            if t.get("streak", 0) >= 3:
                lines.append(_md(f"🔥 Серия: {t['streak']}"))
        else:
            lines.append(_md("🟥 Не то. " + fb["say"]))
        if fb.get("ans"):
            lines.append(_md(f"Твой ответ: {fb['ans']}"))
            if fe and fb.get("kind") in ("almost", "bad") and len(fb["ans"].split()) <= 12:
                dif = nb_diff(fb["ans"], fe["hu"])
                close = _lev(_acc(_nrm(fb["ans"])), _acc(_nrm(fe["hu"]))) <= max(3, len(_nrm(fe["hu"])) // 3)
                if dif and (fb.get("kind") == "almost" or (len(dif) <= 3 and close)):
                    lines.append(_md("Ошибка: " + ", ".join(dif)))
        if fe:
            lines += ["", _md(f"{nb_flag(nb_lang(fe))} {fe['hu']} — {fe['ru']}")]
            if fe.get("note"):
                lines += ["", "💡 " + _md(fe["note"])]
        kb = InlineKeyboardMarkup()
        kb.row(InlineKeyboardButton("🏁 Результат" if last else "➡️ Дальше", callback_data="nb:x"))
        if t.get("hist"):
            kb.row(InlineKeyboardButton("↩️ Ответить заново", callback_data="nb:tu"))
        if fe:
            kb.row(InlineKeyboardButton("✏️ Изменить перевод", callback_data=f"nb:et:{fe['id']}"))
            kb.row(InlineKeyboardButton("↩️ Вернуть в тетрадь" if fe.get("learned") else "🎓 Я выучил", callback_data=f"nb:lt:{fe['id']}"),
                   nb_hot_btn(fe, "t"))
        return "\n".join(lines)[:3500], kb
    while t and t["i"] < len(t["ids"]) and (t["ids"][t["i"]] not in byid or byid[t["ids"][t["i"]]].get("learned")):
        t["i"] += 1                                   # слово удалили или отметили выученным посреди теста
    if not t or t["i"] >= len(t["ids"]):
        ok_n, bad = len(t["ok"]) if t else 0, [byid[i] for i in (t["bad"] if t else []) if i in byid]
        total = ok_n + len(bad)
        pct = (100 * ok_n // total) if total else 0
        verdict = "Сто процентов. Подозреваю, ты подглядывал 🤨" if pct == 100 else "Крепко. Так и держи 💪" if pct >= 70 else "Середнячок. Но пересдача решает всё." if pct >= 40 else "Ну, зато есть куда расти. Пересдавай."
        lines = [_md(f"🧪 Готово: {ok_n} из {total}"), _md(nb_bar(t) if t else ""), "", _md(verdict)]
        if bad:
            lines += ["", _md("Ошибки:")] + [nb_line(e) for e in bad]
        kb = InlineKeyboardMarkup()
        if bad:
            kb.row(InlineKeyboardButton("🎯 Только ошибки", callback_data="nb:r"))
        if t and t.get("all"):
            kb.row(InlineKeyboardButton("🔁 Пересдать", callback_data="nb:rt"))
        kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
        nb["last_bad"] = [e["id"] for e in bad]
        nb["last_all"] = list(t["all"]) if t and t.get("all") else []
        nb["test"] = None
        save_course()
        return "\n".join(lines)[:3500], kb
    e = byid[t["ids"][t["i"]]]
    n = len(t["ids"])
    kb = InlineKeyboardMarkup()
    head = [_md(nb_bar(t)), _md(f"Вопрос {t['i'] + 1} из {n}" + (f" · 🔥 {t['streak']}" if t.get("streak", 0) >= 3 else "")), ""]
    long_ = len(e["hu"].split()) >= 3                  # длинное выражение: вариантов не даём, пишем сами, с подсказкой под спойлером
    use_type = (t.get("mode") or "type") == "type" or long_ or t.get("ft") == t["i"]
    if not use_type:
        direction = random.choice(("hu", "ru"))        # слово → перевод или перевод → слово
        shown, correct = (e["hu"], e["ru"]) if direction == "hu" else (e["ru"], e["hu"])
        wrong = nb_distractors(nb, e, direction, correct)
        if len(wrong) < 3:                              # нет трёх похожих вариантов: выбор был бы угадайкой, значит пишем сами
            use_type = True
            t["ft"] = t["i"]
    if use_type:
        cur = t.get("cur")
        if not (cur and cur.get("type") == "type" and cur.get("i") == t["i"]):
            cur = {"type": "type", "i": t["i"], "hint": 0}
            t["cur"] = cur
        words = len(e["hu"].split())
        size = f"слов: {words}, букв: {len(re.sub(r'[^\w]', '', e['hu']))}"
        nb_widen_ru(e)
        lvl = cur["hint"]
        hint = size if lvl == 0 else nb_hint(e["hu"], lvl)
        hint_line = _md(f"💡 слов: {words} · ") + "||" + _md(nb_hint(e["hu"], lvl + 1)) + "||" if long_ else _md("💡 " + hint)
        lines = head + [_md(e["ru"]), "", _md(f"Напиши это на языке: {nb_flag(nb_lang(e))} {nb_lang(e)}"), _md("(просто отправь сообщением)"), "", hint_line]
        row = []
        if lvl < (1 if long_ else 2):
            row.append(InlineKeyboardButton("💡 Подсказка", callback_data="nb:hn"))
        row.append(InlineKeyboardButton("🤷 Не помню", callback_data="nb:dk"))
        kb.row(*row)
        kb.row(InlineKeyboardButton("⏭ Знаю, пропустить", callback_data="nb:sk"))
        kb.row(InlineKeyboardButton("🔊 Послушать", callback_data="nb:hv"))
        kb.row(InlineKeyboardButton("✏️ Изменить перевод", callback_data=f"nb:et:{e['id']}"))
        kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lt:{e['id']}"), nb_hot_btn(e, "t"))
        if t.get("hist"):
            kb.row(InlineKeyboardButton("↩️ Предыдущий вопрос", callback_data="nb:tu"))
        kb.row(InlineKeyboardButton("⏹ Закончить", callback_data="nb:e"))
        save_course()
        return "\n".join(lines), kb
    if len(wrong) >= 2:
        opts = wrong + [correct]
        random.shuffle(opts)
        t["cur"] = {"opts": opts, "ans": opts.index(correct)}
        lines = head + [_md(f"{nb_flag(nb_lang(e))} {shown}"), "", _md("Ну, и что это значит?" if direction == "hu" else "Как это будет на самом деле?")]
        for k, o in enumerate(opts):
            kb.row(InlineKeyboardButton(f"{OPT_ICONS[k % 4]} {o[:56]}", callback_data=f"nb:m:{k}"))
    else:                                               # слов мало для вариантов: проверяем себя
        t["cur"] = None
        lines = head + [_md(f"{nb_flag(nb_lang(e))} {e['hu']}"), f"||{_md(e['ru'])}||", "",
                        _md("Вспомни перевод, потом нажми на скрытый текст и отметь, знал ли.")]
        kb.row(InlineKeyboardButton("✅ Знал", callback_data="nb:g:1"), InlineKeyboardButton("❌ Не знал", callback_data="nb:g:0"))
    kb.row(InlineKeyboardButton("🔊 Послушать", callback_data="nb:hv"))
    kb.row(InlineKeyboardButton("✏️ Изменить перевод", callback_data=f"nb:et:{e['id']}"))
    kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lt:{e['id']}"), nb_hot_btn(e, "t"))
    if t.get("hist"):
        kb.row(InlineKeyboardButton("↩️ Предыдущий вопрос", callback_data="nb:tu"))
    kb.row(InlineKeyboardButton("⏹ Закончить", callback_data="nb:e"))
    save_course()
    return "\n".join(lines), kb


def nb_synonym_ok(ans, e):
    """Ответ не совпал со словом из тетради: проверяем, не является ли он тоже верным переводом (синоним)."""
    if not client or len(ans.split()) > 6:
        return False
    msgs = [{"role": "system", "content": "Ты строгий проверяющий переводов. Ответь одним словом: ДА, если слово или фраза на языке «%s» является точным переводом русского значения (допустим синоним), иначе НЕТ." % nb_lang(e)},
            {"role": "user", "content": f"Русское значение: {e['ru']}\nОтвет ученика: {ans}"}]
    for model in NB_MODELS[:2]:
        kw = {"extra_body": {"reasoning_effort": "low"}} if model.startswith("openai/gpt-oss") else {}
        try:
            done = client.chat.completions.create(model=model, temperature=0, max_tokens=300, messages=msgs, **kw)
            return (done.choices[0].message.content or "").strip().upper().startswith("ДА")
        except Exception as ex:
            print(f"synonym check ({model}): {ex}")
    return False


# ---------------------------------------------------------------- грамматический тест: слова из тетради внутри времён и конструкций
GRAM_N = 6
GRAM_PROMPT = (
    "Ты помощник по языку «{lang}» для русскоговорящего человека с аутизмом. Составь РОВНО 6 заданий, в которых слова из его списка "
    "стоят в нужной форме. Список (слово: перевод):\n{words}\n"
    "ПРАВИЛА, соблюдай строго: "
    "1) Пиши задание буквально и конкретно: что именно сделать. Без намёков, метафор и общих вопросов. "
    "2) НЕ используй названия времён и грамматические термины (никаких Present Simple, Past, Perfect, пассив, герундий и подобного). Вместо них описывай ситуацию простыми словами: "
    "«это бывает регулярно», «это происходит прямо сейчас», «это случилось вчера и закончилось», «это началось раньше и идёт до сих пор», "
    "«это уже случилось, и результат виден сейчас». Ученик не знает названий и не должен их угадывать, ему нужно понять по смыслу, какую форму ставить. "
    "3) В каждом задании прямо назови слово или выражение из списка, которое надо использовать, например «Используй: come up to». Бери только слова из списка. "
    "4) Не проси объяснять разницу, не задавай абстрактных вопросов и ничего не проси писать: ученик только выбирает вариант. "
    "5) Одно задание проверяет одну вещь. "
    "5а) Для заданий с пропуском: если подставить вариант в пропуск, предложение должно быть целым и грамматически верным. Варианты содержат ТОЛЬКО то, что стоит на месте пропуска, "
    "и не повторяют слова, которые уже есть в предложении (например, нельзя «She ___ the book» с вариантом «borrowed it»: «it» лишнее). "
    "Проверь каждый вариант, подставив его в предложение. "
    "5б) Не оставляй в английском предложении слов-подсказок времени (yesterday, now, every day, already): ситуацию задавай только русской пометкой в скобках, "
    "иначе ответ угадывается без знания формы. "
    "6) Форма зависит от того, ЗАЧЕМ человек это говорит, а не от того, что действие в прошлом (это и так понятно, так не пиши). "
    "Поэтому в КАЖДОМ задании дай короткую сцену по-русски в 1-2 предложениях: что человек видит или о чём рассказывает и зачем произносит фразу. "
    "Сцена должна однозначно показывать нужную форму: например, «ты рассказываешь по порядку, что было вчера» (просто факт из прошлого), "
    "«ты видишь погрызенную собакой книгу и говоришь, что случилось» (важен результат, который виден сейчас), «это происходит прямо сейчас», «это бывает каждый день». "
    "Не называй форму и не пиши «действие произошло в прошлом». Если по сцене подходят две формы, перепиши сцену так, чтобы подходила одна. "
    "ТИПЫ: ВСЕ 6 заданий типа choice, ученик ничего не пишет, а только нажимает на один из трёх вариантов. Чередуй такие виды: "
    "а) предложение на {lang} с пропуском ___, варианты это форма слова на месте пропуска; "
    "б) русское предложение со сценой, варианты это три перевода на {lang}, которые различаются ТОЛЬКО формой глагола (остальное одинаково); "
    "в) три предложения на {lang}, различающиеся только формой глагола, нужно выбрать то, что подходит к сцене. "
    "ВСЕ задания проверяют ТОЛЬКО форму глагола по смыслу сцены. Не проверяй число существительных, артикли, предлоги, порядок слов и правописание. "
    "Варианты в заданиях вида б и в пиши целыми предложениями. "
    "Инструкции и сцены пиши по-русски, примеры на {lang}. В q пиши задание целиком (сцена, потом предложение или вопрос), чтобы его можно было прочитать отдельно. "
    "Поле word: слово или выражение из списка ученика, вокруг которого построено задание, ровно так, как оно написано в списке. "
    "Поле tr это подсказка: русский перевод предложения в верной форме. "
    "В ref ВСЕГДА начинай с самого верного ответа целиком (верный вариант), "
    "потом после « — » 1-2 простых предложения о смысле: почему здесь эта форма, без терминов и без слов «подлежащее», «сказуемое», «множественное число». "
    "Не задавай вопросов про согласование подлежащего и глагола (is/are) и про артикли: только про то, какую форму выбрать по ситуации.Предложения естественные, без выдуманных слов. "
    'Верни ТОЛЬКО JSON: {{"tasks":[{{"type":"choice","q":"...","options":["...","...","..."],"answer":0,"ref":"...","tr":"...","word":"..."}}]}}. '
    "options (ровно 3) и answer (номер верного варианта с нуля) обязательны в каждом задании."
)
GRAM_CHECK_PROMPT = (
    "Ты строгий, но справедливый проверяющий упражнений по языку «{lang}». Тебе дают задание, эталон и ответ ученика. "
    'Верни ТОЛЬКО JSON: {{"verdict":"ok|almost|bad","say":"1-2 коротких предложения по-русски: что верно и что исправить"}}. '
    "ok: по смыслу и грамматике верно, другая корректная формулировка допустима. almost: смысл верен, но есть мелкая ошибка "
    "(артикль, опечатка, орфография). bad: неверно. Для заданий типа explain ставь ok, если суть различия понята, даже простыми словами. "
    "Если задание назвало слово или выражение, которое надо использовать, оно должно быть в ответе. Не придирайся к названиям времён: ученик их не знает. "
    "Если сцена в задании однозначно требует определённую форму (просто факт из прошлого или результат, виден сейчас), ответ в другой форме неверен; если сцена допускает обе, засчитывай обе. "
    "Эталон это лишь ОДИН из допустимых ответов: принимай любой грамматически верный перевод, подходящий по смыслу и по требованиям, "
    "которые прямо названы в задании. Не придирайся к тому, чего в задании не требовали: цифра вместо слова («2» и «two»), синонимы, "
    "порядок слов, выбор времени, если время в задании не указано, и слова из списка ученика, если задание их не называло. "
    "Артикли и пунктуация не считаются ошибкой, максимум «almost». Если ответ мог быть верным при другом прочтении задания, засчитывай его."
)


def _nb_json(system, user, max_tokens=3000):
    """Один JSON-ответ от ИИ: перебираем модели, как и везде."""
    if not client:
        return None
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user[:3000]}]
    for model in NB_MODELS:
        kw = {"extra_body": {"reasoning_effort": "medium"}} if model.startswith("openai/gpt-oss") else {}
        try:
            done = client.chat.completions.create(model=model, temperature=0.4, max_tokens=max_tokens, messages=msgs, **kw)
            m = re.search(r"\{.*\}", done.choices[0].message.content or "", re.S)
            if m:
                return json.loads(m.group(0))
        except Exception as ex:
            print(f"Groq gram ({model}): {str(ex)[:110]}")
    return None


def nb_gram_generate(entries):
    lang = nb_lang(entries[0])
    words = "\n".join(f"{e['hu']}: {e['ru']}" for e in entries)
    d = _nb_json(GRAM_PROMPT.format(lang=lang, words=words) + _ui_note(), "Составь задания.")
    out = []
    for t in (d or {}).get("tasks") or []:
        try:
            typ, q, ref = str(t["type"]).strip(), str(t["q"]).strip(), str(t.get("ref") or "").strip()
            if typ != "choice" or not q or not ref:
                continue
            task = {"type": typ, "q": q, "ref": ref, "tr": str(t.get("tr") or "").strip()}
            w = _nb_norm(str(t.get("word") or ""))
            src = next((e for e in entries if _nb_norm(e["hu"]) == w), None) if w else None
            if src:                                     # слово из тетради, вокруг которого задание: покажем его жирным
                task["word"], task["wru"] = src["hu"], src.get("ru") or ""
            if typ == "choice":
                opts = [str(o).strip() for o in t["options"]]
                ans = int(t["answer"])
                if len(opts) != 3 or not 0 <= ans < 3 or len(set(opts)) != 3:
                    continue
                right = opts[ans]
                random.shuffle(opts)
                task["options"], task["ans"] = opts, opts.index(right)
            out.append(task)
        except Exception:
            continue
    return out[:GRAM_N] if len(out) >= 3 else None


def nb_gram_check(g, e_lang, task, answer):
    d = _nb_json(GRAM_CHECK_PROMPT.format(lang=e_lang) + _ui_note(), f"Задание: {task['q']}\nЭталон: {task['ref']}\nОтвет ученика: {answer}", 800)
    if d and d.get("verdict") in ("ok", "almost", "bad"):
        return d["verdict"], str(d.get("say") or "").strip()
    return None, ""


def nb_gram_start(uid, ids):
    nb = nb_user(uid)
    byid = {e["id"]: e for e in nb["items"]}
    pool = [byid[i] for i in ids if i in byid]
    if not pool:
        return False
    langs = [nb_lang(e) for e in pool]
    top = max(set(langs), key=langs.count)              # задания на одном языке: берём тот, которого среди выбранных больше
    pool = [e for e in pool if nb_lang(e) == top]
    random.shuffle(pool)
    pool.sort(key=lambda e: not e.get("hot"))          # актуальные слова берём в первую очередь
    tasks = nb_gram_generate(pool[:8])
    if not tasks:
        return False
    nb["gt"] = {"tasks": tasks, "i": 0, "marks": [], "fb": None, "ids": list(ids), "lang": nb_lang(pool[0])}
    save_course()
    return True


def nb_gram_bar(g):
    n = len(g["tasks"])
    return "".join(g["marks"] + ["⬜"] * (n - len(g["marks"])))


def _md_hl(text, word):
    """Текст в MarkdownV2, где слово из тетради (если оно встречается как есть) выделено жирным."""
    if not word:
        return _md(text)
    out, pos = [], 0
    for m_ in re.finditer(re.escape(word), text, re.I):
        out += [_md(text[pos:m_.start()]), "*" + _md(m_.group(0)) + "*"]
        pos = m_.end()
    out.append(_md(text[pos:]))
    return "".join(out)


def nb_gram_view(uid):
    nb = nb_user(uid)
    g = nb.get("gt")
    if not g:
        return nb_home_view(uid)
    n = len(g["tasks"])
    kb = InlineKeyboardMarkup()
    if g.get("fb"):
        fb = g["fb"]
        lines = [_md(nb_gram_bar(g)), ""]
        lines.append(_md(fb.get("said") or "🏳️ Ответ ниже."))
        if fb.get("ans"):
            lines.append(_md("Твой ответ: " + fb["ans"]))
        if fb.get("say"):
            lines += ["", _md("💬 " + fb["say"])]
        if fb["v"] != "ok" or fb.get("show_ref"):
            lines += ["", _md("Эталон: " + fb["ref"])]
        last = g["i"] >= n
        kb.row(InlineKeyboardButton("↩️ Назад к вопросу", callback_data="nb:gb"),
               InlineKeyboardButton("🏁 Итог" if last else "➡️ Дальше", callback_data="nb:gx"))
        return "\n".join(lines)[:3800], kb
    if g["i"] >= n:
        good = sum(1 for m_ in g["marks"] if m_ in ("🟩", "🟨"))
        lines = [_md("🧠 Грамматика: готово"), "", _md(nb_gram_bar(g)), _md(f"Верно: {good} из {n}")]
        nb["gt"] = None
        nb["gram_last"] = g.get("ids") or []
        save_course()
        kb.row(InlineKeyboardButton("🔁 Ещё раз (новые задания)", callback_data="nb:gr"))
        kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
        return "\n".join(lines), kb
    task = g["tasks"][g["i"]]
    lines = [_md(nb_gram_bar(g)), _md(f"Задание {g['i'] + 1} из {n}"), ""]
    if task.get("word"):
        lines += [_md("📌 Слово из тетради: ") + "*" + _md(task["word"]) + "*" + (_md(" — " + task["wru"]) if task.get("wru") else ""), ""]
    lines.append(_md_hl(task["q"], task.get("word")))
    if task["type"] == "choice":
        if max(len(o) for o in task["options"]) > 28:     # длинные варианты на кнопке обрезаются: пишем их в сообщении, кнопки только цветные
            lines += [""] + [_md(f"{OPT_ICONS[k % 4]} {o}") for k, o in enumerate(task["options"])]
            kb.row(*[InlineKeyboardButton(OPT_ICONS[k % 4], callback_data=f"nb:gm:{k}") for k in range(len(task["options"]))])
        else:
            for k, o in enumerate(task["options"]):
                kb.row(InlineKeyboardButton(f"{OPT_ICONS[k % 4]} {o[:56]}", callback_data=f"nb:gm:{k}"))
    else:
        lines += ["", _md("(просто отправь ответ сообщением)")]
    if task.get("hinted") and task.get("tr"):
        lines += ["", _md("💡 Перевод: " + task["tr"])]
    can_hint = bool(task.get("tr")) and not task.get("hinted")
    kb.row(InlineKeyboardButton("💡 Подсказка: перевод" if can_hint else "🏳️ Показать ответ", callback_data="nb:gk"),
           InlineKeyboardButton("⏹ Закончить", callback_data="nb:ge"))
    return "\n".join(lines)[:3800], kb


def nb_gram_record(uid, verdict, ans=None, say=""):
    nb = nb_user(uid)
    g = nb["gt"]
    task = g["tasks"][g["i"]]
    g["marks"].append({"ok": "🟩", "almost": "🟨"}.get(verdict, "🟥"))
    said = {"ok": "🟩 Верно! " + random.choice(RIGHT_SAY), "almost": "🟨 Почти. Засчитала, но смотри замечание.",
            "bad": "🟥 Не то. " + random.choice(WRONG_SAY)}[verdict]
    g["fb"] = {"v": verdict, "said": said, "ans": (ans or "")[:300], "say": say, "ref": task["ref"] if task["type"] != "choice" or task["ref"].lower().startswith(task["options"][task["ans"]].lower()) else task["options"][task["ans"]] + (" — " + task["ref"] if task["ref"] else "")}
    g["i"] += 1
    save_course()


def nb_edit_typed(uid, chat_id, text):
    """Ждём новый перевод или написание слова после «✏️ Изменить»: True, если текст принят как правка."""
    nb = U(uid).get("nb") or {}
    ed = nb.get("edit")
    if not ed:
        return False
    e = next((x for x in nb["items"] if x["id"] == ed["id"]), None)
    nb["edit"] = None
    if e and text.strip() and not text.startswith("/"):
        val = text.strip()[:300]
        if ed["f"] == "ru":
            e["ru"] = val
        else:
            e["hu"] = val
            e.pop("forms", None)
        e["mv"] = 1                                     # правку пользователя больше не переписываем «уточнением» значений
        save_course()
    if ed.get("back") == "lq" and nb.get("lq"):
        body, kb = nb_lq_view(uid)
    elif ed.get("back") == "test" and nb.get("test"):
        body, kb = nb_test_view(uid)                    # правили прямо из теста: возвращаемся к вопросу
    else:
        body, kb = nb_detail_view(uid, ed["id"], ed.get("li", -1), ed.get("page", 0)) if e else nb_home_view(uid)
    nb_show(chat_id, body, kb)
    return True


def nb_gram_typed(uid, chat_id, text):
    """Идёт грамматический тест и ждёт текстовый ответ: True, если ответ принят."""
    nb = (U(uid).get("nb") or {})
    g = nb.get("gt")
    if not g or g.get("fb") or g["i"] >= len(g["tasks"]) or g["tasks"][g["i"]]["type"] == "choice":
        return False
    task = g["tasks"][g["i"]]
    nb_user(uid)
    nb_show(chat_id, _md("⏳ Проверяю ответ…"), None)
    verdict, say = nb_gram_check(g, g.get("lang") or DEFAULT_LANG, task, text)
    if verdict is None:                                 # ИИ не ответил: даём эталон и просим оценить себя
        g["fb"] = {"v": "skip", "ans": text[:300], "ref": task["ref"], "said": "ИИ не смог проверить, сравни с эталоном сам.", "self": True}
        g["marks"].append("⬜")
        g["i"] += 1
        save_course()
    else:
        nb_gram_record(uid, verdict, text, say)
    body, kb = nb_gram_view(uid)
    nb_show(chat_id, body, kb)
    return True



def nb_test_typed(uid, chat_id, text):
    """Если идёт тест в режиме «печатать», текст пользователя это ответ. True, если ответ принят."""
    u = U(uid)
    nb = u.get("nb") or {}
    t = nb.get("test")
    cur = t and t.get("cur")
    if not t or not cur or cur.get("type") != "type" or t.get("fb") or t["i"] >= len(t["ids"]):
        return False
    e = next((x for x in nb["items"] if x["id"] == t["ids"][t["i"]]), None)
    if not e:
        return False
    kind = nb_check(text, e["hu"])
    if kind == "bad" and nb_synonym_ok(text, e):
        kind = "synonym"
    right = kind != "bad"
    nb_test_record(uid, e["id"], right, random.choice(RIGHT_SAY if right else WRONG_SAY), ans=text[:80], kind=kind)
    body, kb = nb_test_view(uid)
    nb_sweep(chat_id, None)
    nb_show(chat_id, body, kb)
    return True


# ---------------------------------------------------------------- проверка выученных: вопрос по-русски, ответ пишем сами
def nb_lq_start(uid):
    nb = nb_user(uid)
    ids = [e["id"] for e in nb_waiting(nb) if e.get("ru")]
    random.shuffle(ids)
    nb["test"] = nb["gt"] = nb["edit"] = None
    nb["lq"] = {"ids": ids, "i": 0, "ok": 0, "bad": [], "fb": None} if ids else None
    save_course()


def nb_lq_edit_rows(kb, eid):
    kb.row(InlineKeyboardButton("✏️ Перевод", callback_data=f"nb:qe:{eid}:ru"),
           InlineKeyboardButton("✏️ Слово", callback_data=f"nb:qe:{eid}:hu"))
    kb.row(InlineKeyboardButton("🗑 Удалить", callback_data=f"nb:qd:{eid}"))


def nb_lq_view(uid):
    nb = nb_user(uid)
    q = nb.get("lq")
    if not q:
        return nb_learned_view(uid)
    byid = {e["id"]: e for e in nb_waiting(nb)}
    while q["i"] < len(q["ids"]) and q["ids"][q["i"]] not in byid:
        q["i"] += 1                                   # слово удалили или вернули в тетрадь
    lines = []
    kb = InlineKeyboardMarkup()
    if q.get("fb"):                                   # сначала результат ответа, следующее слово по кнопке
        last = q["i"] >= len(q["ids"])
        kb.row(InlineKeyboardButton("🏁 Результат" if last else "➡️ Дальше", callback_data="nb:qn"))
        if not last:
            kb.row(InlineKeyboardButton("⏹ Закончить", callback_data="nb:lr:0"))
        if any(x["id"] == q.get("last") for x in nb["items"]):
            nb_lq_edit_rows(kb, q["last"])
        return _md(q["fb"]), kb
    if q["i"] >= len(q["ids"]):
        bad = [e for e in nb["items"] if e["id"] in q["bad"]]
        lines += [_md("🏁 Проверка окончена"), _md(f"В архив: {q['ok']}"), _md(f"Остались в выученных: {len(bad)}")]
        if bad:
            lines += [""] + [nb_line(e) for e in bad]
        nb["lq"] = None
        save_course()
        kb.row(InlineKeyboardButton("⬅️ К выученным", callback_data="nb:lr:0"))
        kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
        return "\n".join(lines)[:3500], kb
    e = byid[q["ids"][q["i"]]]
    lines += [_md(f"Проверка выученных · {q['i'] + 1} из {len(q['ids'])}"), "", _md(e["ru"]), "",
              _md(f"Напиши перевод: {nb_flag(nb_lang(e))} {nb_lang(e)}"), _md("(просто отправь сообщением)")]
    kb.row(InlineKeyboardButton("🤷 Не помню", callback_data="nb:qk"))
    nb_lq_edit_rows(kb, e["id"])
    kb.row(InlineKeyboardButton("⏹ Закончить", callback_data="nb:lr:0"))
    return "\n".join(lines)[:3500], kb


def nb_lq_answer(uid, ans):
    """ans=None значит «не помню». Верный ответ переносит слово в архив."""
    nb = nb_user(uid)
    q = nb.get("lq")
    if not q or q.get("fb") or q["i"] >= len(q["ids"]):
        return
    e = next((x for x in nb_waiting(nb) if x["id"] == q["ids"][q["i"]]), None)
    if e:
        q["last"] = e["id"]
        right = False
        if ans:
            strip = (lambda x: re.sub(r"^(to|a|an|the)\s+", "", _nrm(x))) if nb_lang(e) == "Английский" else _nrm
            # опечатка не засчитывается: в архив только то, что написано верно (или точный синоним)
            kind = nb_check(strip(ans), strip(e["hu"]))
            right = kind == "ok" or (kind == "bad" and nb_synonym_ok(ans, e))
        if right:
            e["archived"] = True
            q["ok"] += 1
            q["fb"] = f"✅ Верно! «{e['hu']}» ушло в архив."
        else:
            q["bad"].append(e["id"])
            q["fb"] = (f"Твой ответ: {ans}. Правильно: {e['hu']}. Слово осталось в выученных." if ans
                       else f"❌ Правильно: {e['hu']}. Слово осталось в выученных.")
    q["i"] += 1
    save_course()


def nb_lq_typed(uid, chat_id, text):
    """True, если идёт проверка выученных и текст принят как ответ."""
    if not (U(uid).get("nb") or {}).get("lq"):
        return False
    q = nb_user(uid)["lq"]
    if q.get("fb"):                                   # на экране результата любое сообщение значит «дальше»
        q["fb"] = None
        save_course()
    else:
        nb_lq_answer(uid, text[:200])
    body, kb = nb_lq_view(uid)
    nb_sweep(chat_id, None)
    nb_show(chat_id, body, kb)
    return True


def nb_hist(t, eid, right):
    """Запоминает ответ до его записи, чтобы можно было вернуться на вопрос назад."""
    t.setdefault("hist", []).append({"id": eid, "i": t["i"], "right": right, "streak": t.get("streak", 0)})


def nb_test_undo(t):
    """Отменяет последний ответ: слово снова текущий вопрос. True, если было что отменять."""
    if not t or not t.get("hist"):
        return False
    h = t["hist"].pop()
    lst = t["ok"] if h["right"] else t["bad"]
    if h["id"] in lst:
        lst.reverse()
        lst.remove(h["id"])
        lst.reverse()
    if t.get("marks"):
        t["marks"].pop()
    t["streak"] = h["streak"]
    t["i"] = h["i"]
    t["fb"] = None
    t["cur"] = None
    return True


def nb_test_record(uid, eid, right, say, ans=None, kind=None):
    t = nb_user(uid)["test"]
    nb_hist(t, eid, right)
    (t["ok"] if right else t["bad"]).append(eid)
    t["marks"].append("🟩" if right else "🟥")
    t["streak"] = t.get("streak", 0) + 1 if right else 0
    t["fb"] = {"id": eid, "right": right, "say": say, "ans": ans if (not right or kind in ("almost", "synonym")) else None, "kind": kind}
    if right and kind not in ("almost", "synonym"):      # верно с первого раза: сразу следующий вопрос, окно ответа только для ошибок и «почти»
        t["fb"] = None
    t["cur"] = None
    t["i"] += 1
    save_course()


def _store_id_reply(m):
    try:
        bot.send_message(m.chat.id, f"STORE_CHAT_ID = {m.chat.id}")
    except Exception as e:
        print(f"storeid: {e}")


if callable(getattr(bot, "channel_post_handler", None)) and hasattr(telebot.TeleBot, "channel_post_handler"):
    @bot.channel_post_handler(func=lambda m: (getattr(m, "text", None) or "").strip().startswith("/storeid"))
    def storeid_channel(m):
        _store_id_reply(m)


@bot.message_handler(commands=["tetrad", "notebook"])
def cmd_tetrad(message):
    uid = message.from_user.id
    all_users.add(uid)
    nb_user(uid)["lq"] = None
    nb_sweep(message.chat.id, message.message_id)
    text, kb = nb_home_view(uid)
    nb_show(message.chat.id, text, kb)


@bot.message_handler(commands=["last"])
def cmd_last(message):
    uid = message.from_user.id
    all_users.add(uid)
    nb = nb_user(uid)
    if nb.get("ui") is None and not nb["items"]:
        nb_start(uid, message.chat.id)
        return
    nb["lq"] = nb["edit"] = None
    nb_sweep(message.chat.id, message.message_id)
    text, kb = nb_last_view(uid)
    nb_show(message.chat.id, text, kb)


def nb_ask_lang(uid, chat_id):
    """Первое сообщение нового пользователя: выбор языка интерфейса (по-английски)."""
    text, kb = nb_lang_pick_view(True)
    nb_show(chat_id, text, kb, header=False)


def nb_start(uid, chat_id):
    nb = nb_user(uid)
    if nb.get("ui") is None:
        nb_ask_lang(uid, chat_id)
        return
    if nb["items"]:
        text, kb = nb_home_view(uid)
        nb_show(chat_id, text, kb)
        return
    _prefix[chat_id] = _tr("Привет! Это Réka. Я твоя умная тетрадь для языков. Пиши мне любое слово, фразу, место или песню, "
                        "которые встретил: на венгерском, английском, испанском, по-русски, как угодно. Я переведу и положу на нужную "
                        "полку. Ничего учить и сдавать не надо.")
    text, kb = nb_home_view(uid)
    bot.send_message(chat_id, text, parse_mode="MarkdownV2", reply_markup=_tr_kb(kb))


def nb_next(uid, chat_id):
    text, kb = nb_home_view(uid)
    nb_show(chat_id, text, kb)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("nb:"))
def on_nb(call):
    uid = call.from_user.id
    chat = call.message.chat.id
    _ui.lang = "ru"
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    p = call.data.split(":")
    after_voice = None
    try:
        nb = nb_user(uid)
        nb_sweep(chat, call.message.message_id)
        act = p[1]
        if act != "ed":
            nb["edit"] = None                              # ушёл с экрана правки: следующий текст снова обычная запись
        if act not in ("qs", "qk", "qn", "qe", "qc", "qd", "qy"):
            nb["lq"] = None                                # ушёл из проверки выученных
        if act == "f":
            text, kb = nb_home_view(uid)
        elif act == "l":
            text, kb = nb_feed_view(uid, int(p[2]), "new", 0)
        elif act == "fd":
            text, kb = nb_feed_view(uid, int(p[2]), p[3], int(p[4]))
        elif act == "fm":
            li, mode, index = int(p[2]), p[3], int(p[4])
            items = nb_feed_items(nb, nb["langs"][li], mode)
            e = items[index] if 0 <= index < len(items) else None
            kb = InlineKeyboardMarkup()
            if e:
                kb.row(InlineKeyboardButton("🔊 Послушать", callback_data=f"nb:au:{e['id']}"),
                       InlineKeyboardButton("📖 Подробнее", callback_data=f"nb:o:{e['id']}:-3:{index}"))
                if e.get("learned"):
                    kb.row(InlineKeyboardButton("↩️ Вернуть в тетрадь", callback_data=f"nb:lu:{e['id']}:{index}"))
                else:
                    kb.row(InlineKeyboardButton("🎓 Я выучил", callback_data=f"nb:lm:{e['id']}:-3:{index}"),
                           InlineKeyboardButton("⭐ Убрать из актуальных" if e.get("hot") else "⭐ В актуальные",
                                                callback_data=f"nb:hot:{e['id']}:f:{li}:{mode}:{index}"))
            kb.row(InlineKeyboardButton("🕘 Последнее слово", callback_data="nb:last"))
            lb = nb_learned_btn(nb)
            if lb:
                kb.row(lb)
            kb.row(InlineKeyboardButton("🆕 По новизне" + (" ✓" if mode == "new" else ""), callback_data=f"nb:fd:{li}:new:0"),
                   InlineKeyboardButton("🔀 Случайные" + (" ✓" if mode == "mix" else ""), callback_data=f"nb:fd:{li}:mix:0"))
            kb.row(InlineKeyboardButton("🧪 Тест", callback_data=f"nb:s:{li}:-1"),
                   InlineKeyboardButton("⬅️ К языкам", callback_data="nb:f"))
            kb.row(InlineKeyboardButton("✖️ Закрыть меню", callback_data=f"nb:fc:{li}:{mode}:{index}"))
            text = _md("☰ *Меню карточки*\nВыбери действие или вернись к ленте.")
        elif act == "fc":
            text, kb = nb_feed_view(uid, int(p[2]), p[3], int(p[4]))
        elif act == "fr":
            nb.setdefault("feed_orders", {}).pop(nb["langs"][int(p[2])], None)
            save_course()
            text, kb = nb_feed_view(uid, int(p[2]), "mix", 0)
        elif act == "ln":
            text, kb = nb_list_view(uid, int(p[2]), int(p[3]))
        elif act == "lz":
            text, kb = nb_list_view(uid, int(p[2]), int(p[3]), delete=True)
        elif act == "ly":
            eid, li, page = int(p[2]), int(p[3]), int(p[4])
            nb["items"] = [e for e in nb["items"] if e["id"] != eid]
            save_course()
            lang = nb["langs"][li] if 0 <= li < len(nb["langs"]) else None
            if lang and any(nb_lang(e) == lang for e in nb["items"]):
                text, kb = nb_list_view(uid, li, page, delete=True)
            else:
                text, kb = nb_home_view(uid)
        elif act in ("t", "z", "w"):
            text, kb = nb_list_view(uid, int(p[2]), 0, delete=(act == "z"))
        elif act == "o":
            try:
                _aq(call.id, "Секунду…")
            except Exception:
                pass
            text, kb = nb_detail_view(uid, int(p[2]), int(p[3]), int(p[4]))
        elif act == "rc":
            e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
            if not e:
                text, kb = nb_home_view(uid)
            else:
                e["rc"] = e.get("rc", 0) + 1
                d = nb_analyze(e.get("src") or e["hu"], force=nb_lang(e), recheck=e.get("ru") or "?", skip=e["rc"])
                if d and d.get("ru"):
                    same = d["hu"] and nb_check(d["hu"], e["hu"]) != "bad"     # слово не подменяем другим: только поправка написания
                    e.update(ru=d["ru"], note=(d["note"] or e.get("note", "")) if same else e.get("note", ""), hu=d["hu"] if same else e["hu"])
                    e.pop("forms", None)
                    save_course()
                text, kb = nb_card(dict(e, dup=False)), nb_markup(e["id"], e.get("hot"))
        elif act == "av":
            e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
            if e and e.get("forms"):
                if not send_speech(chat, ". ".join(f["t"] for f in e["forms"]), voice_for(nb_lang(e))):
                    _aq(call.id, "Не получилось озвучить, попробуй позже")
            return
        elif act == "pz":
            nb["push"] = nb.get("push") is False
            save_course()
            _aq(call.id, "Слово каждый час: включено" if nb["push"] else "Напоминания выключены")
            text, kb = nb_home_view(uid)
        elif act == "au":
            e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
            if e and e.get("hu"):
                if not send_speech(chat, e["hu"], voice_for(nb_lang(e))):
                    _aq(call.id, "Не получилось озвучить, попробуй позже")
            return
        elif act == "lg":
            eid = int(p[2])
            e = next((x for x in nb["items"] if x["id"] == eid), None)
            if not e:
                text, kb = nb_home_view(uid)
            else:
                text = _md(f"🌐 На каком языке «{e['hu']}»?")
                kb = InlineKeyboardMarkup()
                row = []
                for k, l in enumerate(LANG_CHOICES):
                    row.append(InlineKeyboardButton(f"{nb_flag(l)} {l}", callback_data=f"nb:ls:{eid}:{k}"))
                    if len(row) == 2:
                        kb.row(*row)
                        row = []
                if row:
                    kb.row(*row)
                kb.row(InlineKeyboardButton("⬅️ Назад", callback_data=f"nb:cd:{eid}"))
        elif act == "cd":
            e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
            text, kb = (nb_card(e), nb_markup(e["id"], e.get("hot"))) if e else nb_home_view(uid)
        elif act == "ls":
            eid, k = int(p[2]), int(p[3])
            e = next((x for x in nb["items"] if x["id"] == eid), None)
            if not e or not (0 <= k < len(LANG_CHOICES)):
                text, kb = nb_home_view(uid)
            else:
                lang = LANG_CHOICES[k]
                nb["pref"] = lang
                d = nb_analyze(e.get("src") or e["hu"], force=lang)
                e["lang"], e["force"] = lang, lang
                e.pop("forms", None)
                if d and d.get("hu"):
                    e.update(pos=d["pos"], hu=d["hu"], ru=d["ru"], note=d["note"], pending=False, v=3)
                else:
                    e["pending"], e["tries"] = True, 0
                twin = next((x for x in nb["items"] if x["id"] != e["id"] and nb_lang(x) == lang and _nb_norm(x["hu"]) == _nb_norm(e["hu"])), None)
                if twin:
                    nb["items"] = [x for x in nb["items"] if x["id"] != e["id"]]
                    e = dict(twin, dup=True)
                if lang not in nb["langs"]:
                    nb["langs"].append(lang)
                save_course()
                text, kb = nb_card(e), nb_markup(e["id"], e.get("hot"))
        elif act == "y":
            eid, li, fi, page = map(int, p[2:6])
            nb["items"] = [e for e in nb["items"] if e["id"] != eid]
            save_course()
            if any(nb_lang(e) == nb["langs"][li] and nb_folder(e) == FOLDERS[fi] for e in nb["items"]):
                text, kb = nb_topic_view(uid, li, fi, page, delete=True)
            else:
                text, kb = nb_home_view(uid)
        elif act == "s":                                   # открыть выбор слов для теста
            li_ = int(p[2])
            if li_ == -1:                                  # язык не выбран: если языков несколько, сначала спрашиваем
                have = [l for l in nb["langs"] if any(nb_lang(e) == l and e.get("ru") for e in nb_act(nb))]
                if len(have) > 1:
                    text, kb = nb_test_lang_view(uid)
                    nb_show(chat, text, kb)
                    return
                li_ = nb["langs"].index(have[0]) if have else -1
            nb["tsel"] = []
            text, kb = nb_select_view(uid, li_, int(p[3]), 0)
        elif act == "ah":                                  # выбрать только актуальные
            li, fi, page = int(p[2]), int(p[3]), int(p[4])
            sel = set(nb.get("tsel") or []) | {e["id"] for e in nb_pool(nb, li, fi) if e.get("hot")}
            nb["tsel"] = sorted(sel)
            save_course()
            text, kb = nb_select_view(uid, li, fi, page)
        elif act == "hot":                                 # ⭐ актуальное: вкл/выкл
            eid = int(p[2])
            e = next((x for x in nb["items"] if x["id"] == eid), None)
            if not e:
                text, kb = nb_home_view(uid)
            else:
                if e.get("hot"):
                    e.pop("hot", None)
                    msg_t = "Убрала из актуальных"
                else:
                    e["hot"] = True
                    msg_t = "⭐ Добавила в актуальные"
                save_course()
                try:
                    _aq(call.id, msg_t)
                except Exception:
                    pass
                where = p[3] if len(p) > 3 else "c"
                if where == "t":
                    text, kb = nb_test_view(uid) if nb.get("test") else nb_home_view(uid)
                elif where == "d":
                    text, kb = nb_detail_view(uid, eid, int(p[4]), int(p[5]))
                elif where == "f":
                    text, kb = nb_feed_view(uid, int(p[4]), p[5], int(p[6]))
                else:
                    text, kb = nb_card(e), nb_markup(eid, e.get("hot"))
        elif act == "p":
            text, kb = nb_select_view(uid, int(p[2]), int(p[3]), int(p[4]))
        elif act in ("c", "a", "n"):
            eid_or = int(p[2]) if act == "c" else None
            li, fi, page = (int(p[3]), int(p[4]), int(p[5])) if act == "c" else (int(p[2]), int(p[3]), int(p[4]))
            sel = set(nb.get("tsel") or [])
            if act == "c":
                sel ^= {eid_or}
            else:
                ids = {e["id"] for e in nb_pool(nb, li, fi)}
                sel = (sel | ids) if act == "a" else (sel - ids)
            nb["tsel"] = sorted(sel)
            save_course()
            text, kb = nb_select_view(uid, li, fi, page)
        elif act == "go":
            li, fi = int(p[2]), int(p[3])
            ids = [e["id"] for e in nb_pool(nb, li, fi) if e["id"] in set(nb.get("tsel") or [])]
            if not ids:
                _aq(call.id, "Сначала отметь слова")
                return
            nb_test_start(uid, ids)
            text, kb = nb_test_view(uid)
        elif act == "hn":
            t = nb.get("test")
            cur = t and t.get("cur")
            if cur and cur.get("type") == "type" and not t.get("fb"):
                cur["hint"] = min(cur.get("hint", 0) + 1, 2)
            text, kb = nb_test_view(uid)
        elif act == "hv":
            t = nb.get("test")
            cur = t and t.get("cur")
            e = cur and not t.get("fb") and t["i"] < len(t["ids"]) and next((x for x in nb["items"] if x["id"] == t["ids"][t["i"]]), None)
            if e:
                send_speech(chat, e["hu"], voice_for(nb_lang(e)))
            return
        elif act == "dk":
            t = nb.get("test")
            cur = t and t.get("cur")
            if not cur or t.get("fb"):
                return
            nb_test_record(uid, t["ids"][t["i"]], False, random.choice(WRONG_SAY))   # «Не помню»: сразу ответ; послушать можно кнопкой 🔊 на вопросе
            text, kb = nb_test_view(uid)
        elif act == "sk":                                  # «Знаю, но писать лень»: засчитываем как верный и идём дальше
            t = nb.get("test")
            cur = t and t.get("cur")
            if not cur or t.get("fb") or t["i"] >= len(t["ids"]):
                return
            nb_test_record(uid, t["ids"][t["i"]], True, "", kind="skip")
            text, kb = nb_test_view(uid)
        elif act == "tm":
            nb["tmode"] = "choice" if (nb.get("tmode") or "type") == "type" else "type"
            save_course()
            text, kb = nb_select_view(uid, int(p[2]), int(p[3]), int(p[4]))
        elif act == "m":
            t = nb.get("test")
            cur = t and t.get("cur")
            if not cur or t.get("fb") or t["i"] >= len(t["ids"]):
                return
            right = int(p[2]) == cur["ans"]
            eid = t["ids"][t["i"]]
            nb_hist(t, eid, right)
            (t["ok"] if right else t["bad"]).append(eid)
            t["marks"].append("🟩" if right else "🟥")
            t["streak"] = t.get("streak", 0) + 1 if right else 0
            t["fb"] = {"id": eid, "right": right, "say": random.choice(RIGHT_SAY if right else WRONG_SAY)}
            if right:
                t["fb"] = None                              # верный выбор: сразу дальше
            if not right:                                   # показываем, что значит выбранный неверный вариант
                try:
                    pick = cur["opts"][int(p[2])]
                except Exception:
                    pick = ""
                if pick:
                    other = next((x for x in nb["items"] if _nb_norm(x["hu"]) == _nb_norm(pick) or _nb_norm(x.get("ru")) == _nb_norm(pick)), None)
                    if other:
                        pair = f"{other['hu']} — {other['ru']}"
                        t["fb"]["ans"] = pair
                    else:
                        t["fb"]["ans"] = pick
            t["cur"] = None
            t["i"] += 1
            save_course()
            text, kb = nb_test_view(uid)
        elif act in ("gg", "gr"):
            if act == "gg":
                li, fi = int(p[2]), int(p[3])
                ids = [e["id"] for e in nb_pool(nb, li, fi) if e["id"] in set(nb.get("tsel") or [])]
            else:
                ids = [i for i in (nb.get("gram_last") or []) if any(e["id"] == i for e in nb["items"])]
            if not ids:
                _aq(call.id, "Сначала отметь слова")
                return
            nb_show(chat, _md("⏳ Составляю задания из твоих слов… Это займёт несколько секунд."), None)
            if nb_gram_start(uid, ids):
                text, kb = nb_gram_view(uid)
            else:
                text, kb = _md("Не получилось составить задания. Попробуй ещё раз через минуту."), InlineKeyboardMarkup()
                kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"))
        elif act == "et":                                  # правка перевода из теста
            eid = int(p[2])
            e = next((x for x in nb["items"] if x["id"] == eid), None)
            if not e or not nb.get("test"):
                text, kb = nb_home_view(uid)
            else:
                nb["edit"] = {"id": eid, "f": "ru", "li": -1, "page": 0, "back": "test"}
                save_course()
                text = "\n".join([_md("✏️ Пришли новый перевод."), "", _md(f"Сейчас: {e['ru']}"), "",
                                   _md("Просто отправь сообщение, и оно заменит старое.")])
                kb = InlineKeyboardMarkup()
                kb.row(InlineKeyboardButton("↩️ Отмена", callback_data="nb:ec"))
        elif act == "ec":
            text, kb = nb_test_view(uid) if nb.get("test") else nb_home_view(uid)
        elif act == "tu":                                  # назад: отменить последний ответ
            if not nb_test_undo(nb.get("test")):
                _aq(call.id, "Назад некуда")
                return
            save_course()
            text, kb = nb_test_view(uid)
        elif act in ("lm", "lu", "lt"):                    # выучил / вернуть в тетрадь
            eid = int(p[2])
            e = next((x for x in nb["items"] if x["id"] == eid), None)
            if not e:
                text, kb = nb_home_view(uid)
            else:
                if act == "lm" or (act == "lt" and not e.get("learned")):
                    e["learned"] = True
                    e.pop("archived", None)
                    e.pop("hot", None)                 # выученное уже не «актуальное»
                    e["learned_ts"] = budapest_now().isoformat()
                    msg_t = "🎓 Переехало в выученные"
                else:
                    e.pop("learned", None)
                    e.pop("learned_ts", None)
                    e.pop("archived", None)
                    msg_t = "↩️ Вернула в тетрадь"
                save_course()
                try:
                    _aq(call.id, msg_t)
                except Exception:
                    pass
                if act == "lt":
                    text, kb = nb_test_view(uid) if nb.get("test") else nb_home_view(uid)
                elif act == "lm" and len(p) > 3 and p[3] == "-3":
                    state = nb.get("feed") or {}
                    li_feed = nb.get("langs", []).index(state.get("lang")) if state.get("lang") in nb.get("langs", []) else 0
                    text, kb = nb_feed_view(uid, li_feed, state.get("mode", "new"), int(p[4]) if len(p) > 4 else 0)
                    text = _md(f"🎓 «{e['hu']}» теперь в выученных") + "\n\n" + text
                elif act == "lu":
                    text, kb = nb_learned_view(uid, int(p[3]) if len(p) > 3 else 0)
                    if not any(x.get("learned") for x in nb["items"]):
                        text, kb = nb_home_view(uid)
                else:
                    li = int(p[3]) if len(p) > 3 else -1
                    lang = nb["langs"][li] if 0 <= li < len(nb["langs"]) else None
                    if lang and any(nb_lang(x) == lang for x in nb_act(nb)):
                        text, kb = nb_list_view(uid, li, int(p[4]) if len(p) > 4 else 0)
                    else:
                        text, kb = nb_home_view(uid)
        elif act == "lr":
            text, kb = nb_learned_view(uid, int(p[2]) if len(p) > 2 else 0)
        elif act in ("vz", "vy"):                          # удаление из выученных / проверенных
            if act == "vy":
                nb["items"] = [e for e in nb["items"] if e["id"] != int(p[2])]
                save_course()
                arch, page = bool(int(p[3])), int(p[4])
            else:
                arch, page = bool(int(p[2])), int(p[3])
            text, kb = nb_learned_view(uid, page, archive=arch, delete=True)
        elif act == "qe":                                  # правка из проверки выученных
            e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
            if not e:
                text, kb = nb_lq_view(uid)
            else:
                nb["edit"] = {"id": e["id"], "f": p[3], "li": -2, "page": 0, "back": "lq"}
                save_course()
                what = "перевод" if p[3] == "ru" else "слово (как оно должно быть записано)"
                text = "\n".join([_md(f"✏️ Пришли новый {what}."), "", _md(f"Сейчас: {e[p[3]]}"), "",
                                   _md("Просто отправь сообщение, и оно заменит старое.")])
                kb = InlineKeyboardMarkup()
                kb.row(InlineKeyboardButton("↩️ Отмена", callback_data="nb:qc"))
        elif act == "qc":
            text, kb = nb_lq_view(uid)
        elif act == "qd":
            e = next((x for x in nb["items"] if x["id"] == int(p[2])), None)
            if not e:
                text, kb = nb_lq_view(uid)
            else:
                text = _md(f"🗑 Удалить слово «{e['ru'] or e['hu']}»?")
                kb = InlineKeyboardMarkup()
                kb.row(InlineKeyboardButton("🗑 Да, удалить", callback_data=f"nb:qy:{e['id']}"),
                       InlineKeyboardButton("↩️ Отмена", callback_data="nb:qc"))
        elif act == "qy":
            nb["items"] = [e for e in nb["items"] if e["id"] != int(p[2])]
            save_course()
            text, kb = nb_lq_view(uid)
        elif act == "ar":
            text, kb = nb_learned_view(uid, int(p[2]), archive=True)
        elif act == "qs":
            nb_lq_start(uid)
            text, kb = nb_lq_view(uid)
        elif act == "qk":
            nb_lq_answer(uid, None)
            text, kb = nb_lq_view(uid)
        elif act == "qn":
            if nb.get("lq"):
                nb["lq"]["fb"] = None
                save_course()
            text, kb = nb_lq_view(uid)
        elif act == "last":
            text, kb = nb_last_view(uid)
        elif act == "ul":
            text, kb = nb_lang_pick_view()
            nb_show(chat, text, kb, header=False)
            return
        elif act == "uc":
            first = nb.get("ui") is None
            code = p[2] if p[2] in LANGUAGES else "en"
            if code not in ("ru", "en") and code not in _TABLES:
                _ui.lang = "en"
                nb_show(chat, _md("⏳ One moment…"), None, header=False)
                ui_ensure(code)
            nb["ui"] = code
            _ui.lang = code
            active_trainings.setdefault(uid, {"lang": code, "step": 0, "recent": []})["lang"] = code
            save_users()
            save_course()
            if first and not nb["items"]:
                nb_start(uid, chat)
                return
            text, kb = nb_home_view(uid)
        elif act == "ed":
            eid, fld = int(p[2]), p[3]
            e = next((x for x in nb["items"] if x["id"] == eid), None)
            if not e:
                text, kb = nb_home_view(uid)
            else:
                nb["edit"] = {"id": eid, "f": fld, "li": int(p[4]), "page": int(p[5])}
                save_course()
                what = "перевод" if fld == "ru" else "слово (как оно должно быть записано)"
                text = "\n".join([_md(f"✏️ Пришли новый {what}."), "", _md(f"Сейчас: {e['ru'] if fld == 'ru' else e['hu']}"), "",
                                   _md("Просто отправь сообщение, и оно заменит старое.")])
                kb = InlineKeyboardMarkup()
                kb.row(InlineKeyboardButton("↩️ Отмена", callback_data=f"nb:o:{eid}:{p[4]}:{p[5]}"))
        elif act == "gm":
            g = nb.get("gt")
            if g and not g.get("fb") and g["i"] < len(g["tasks"]) and g["tasks"][g["i"]]["type"] == "choice":
                task = g["tasks"][g["i"]]
                k = int(p[2])
                nb_gram_record(uid, "ok" if k == task["ans"] else "bad", task["options"][k] if 0 <= k < 3 else "")
            text, kb = nb_gram_view(uid)
        elif act == "gk":
            g = nb.get("gt")
            if g and not g.get("fb") and g["i"] < len(g["tasks"]):
                task = g["tasks"][g["i"]]
                if task.get("tr") and not task.get("hinted"):      # первое нажатие: только перевод, ответ не показываем
                    task["hinted"] = True
                    save_course()
                else:
                    nb_gram_record(uid, "bad")
                    g["fb"]["v"], g["fb"]["said"] = "skip", "🏳️ Не знаешь, ничего страшного. Смотри ответ."
            text, kb = nb_gram_view(uid)
        elif act == "gb":
            g = nb.get("gt")
            if g and g.get("fb") and g["marks"] and g["i"] > 0:       # отменяем ответ: вопрос снова открыт, подсказка остаётся
                g["i"] -= 1
                g["marks"].pop()
                g["fb"] = None
                save_course()
            text, kb = nb_gram_view(uid)
        elif act == "gx":
            g = nb.get("gt")
            if g:
                g["fb"] = None
                save_course()
            text, kb = nb_gram_view(uid)
        elif act == "ge":
            g = nb.get("gt")
            if g:
                g["i"], g["fb"] = len(g["tasks"]), None
                g["marks"] += ["⬜"] * (len(g["tasks"]) - len(g["marks"]))
            text, kb = nb_gram_view(uid)
        elif act == "x":
            t = nb.get("test")
            if t:
                t["fb"] = None
                save_course()
            text, kb = nb_test_view(uid)
        elif act == "g":
            t = nb.get("test")
            if t and t["i"] < len(t["ids"]):
                nb_hist(t, t["ids"][t["i"]], p[2] == "1")
                (t["ok"] if p[2] == "1" else t["bad"]).append(t["ids"][t["i"]])
                t["marks"].append("🟩" if p[2] == "1" else "🟥")
                t["streak"] = t.get("streak", 0) + 1 if p[2] == "1" else 0
                t["i"] += 1
                save_course()
            text, kb = nb_test_view(uid)
        elif act == "e":
            t = nb.get("test")
            if t:
                t["i"] = len(t["ids"])
                t["fb"] = None
            text, kb = nb_test_view(uid)
        elif act == "rt":
            ids = [i for i in (nb.get("last_all") or []) if any(e["id"] == i for e in nb["items"])]
            if not ids:
                text, kb = nb_home_view(uid)
            else:
                nb_test_start(uid, ids)
                text, kb = nb_test_view(uid)
        elif act == "r":
            ids = [i for i in (nb.get("last_bad") or []) if any(e["id"] == i for e in nb["items"])]
            if not ids:
                text, kb = nb_home_view(uid)
            else:
                nb_test_start(uid, ids)
                text, kb = nb_test_view(uid)
        elif act == "d":
            gone = next((e for e in nb["items"] if e["id"] == int(p[2])), None)
            nb["items"] = [e for e in nb["items"] if e["id"] != int(p[2])]
            save_course()
            if gone and gone.get("learned"):
                text, kb = nb_learned_view(uid, archive=bool(gone.get("archived")))
            else:
                text, kb = nb_home_view(uid)
            text = _md("🗑 Удалила.") + "\n\n" + text
        else:
            return
        nb_show(chat, text, kb, header=(act not in ("l", "fd", "fc", "fr")))
        if after_voice:                                  # голосовое шлём после правки: иначе оно бы удалилось вместе со старым
            send_speech(chat, after_voice[0], after_voice[1])
    except Exception as e:
        print(f"Ошибка тетради: {e}")


def nb_fill_pending(uid, limit=3):
    """Дозаполняем непереведённое и раскладываем по новым полкам записи, сделанные раньше."""
    nb = U(uid).get("nb")
    if not nb or not client:
        return
    n = 0
    for e in nb["items"]:
        if (e.get("pending") or e.get("v") != 3) and e.get("tries", 0) < 3 and n < limit and e.get("src") != "meme":
            n += 1
            e["tries"] = e.get("tries", 0) + 1
            d = nb_analyze(e.get("src") or e["hu"], prefer=nb.get("pref") or DEFAULT_LANG, force=e.get("force"))
            if d and d["hu"]:
                e.update(lang=d["lang"], pos=d["pos"], hu=d["hu"], ru=d["ru"], note=d["note"], pending=False, v=3)
                if d["lang"] not in nb["langs"]:
                    nb["langs"].append(d["lang"])
    if n:
        save_course()


def _push_hours():
    try:
        a, b = os.getenv("NB_PUSH_HOURS", "9-21").split("-")
        return int(a), int(b)
    except Exception:
        return 9, 21


def nb_push_view(uid, e):
    nb = nb_user(uid)
    li = nb["langs"].index(nb_lang(e)) if nb_lang(e) in nb["langs"] else 0
    lines = [_md(f"{nb_flag(nb_lang(e))} {e['hu']}"), nb_ru_md(e["ru"]), "", _md("🔔 Слово из тетради")]      # слово первым: его видно в уведомлении
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🔊 Послушать", callback_data=f"nb:au:{e['id']}"),
           InlineKeyboardButton("📖 Подробнее", callback_data=f"nb:o:{e['id']}:{li}:0"))
    kb.row(InlineKeyboardButton("📚 Тетрадь", callback_data="nb:f"),
           InlineKeyboardButton("🔕 Выключить", callback_data="nb:pz"))
    return "\n".join(lines), kb


def nb_push(uid, now):
    """Раз в час (с 9 до 21 по Будапешту) присылает слово из тетради: то, что показывали давнее всех. Не мешает тесту и свежему диалогу."""
    nb = U(uid).get("nb")
    if not nb or nb.get("push") is False or not nb.get("items"):
        return
    a, b = _push_hours()
    key = f"{now.date()}-{now.hour}"
    if not (a <= now.hour <= b) or nb.get("push_h") == key:
        return
    idle = time.time() - nb.get("shown_at", 0)
    if idle < 300 or ((nb.get("test") or nb.get("gt") or nb.get("lq") or nb.get("edit")) and idle < 1800):     # недоделанный тест старше получаса не считается
        return
    nb["test"] = None
    nb["gt"] = None
    nb["lq"] = None
    nb["edit"] = None
    pool = [e for e in nb_act(nb) if e.get("ru") and e.get("hu")]
    if not pool:
        return
    hot = [e for e in pool if e.get("hot")]
    if hot:
        pool = hot                                      # слово часа берём из актуальных
    pool.sort(key=lambda e: e.get("ps", 0))
    e = random.choice(pool[:5])
    nb["push_h"] = key
    e["ps"] = time.time()
    body, kb = nb_push_view(uid, e)
    print(f"[слово часа] {uid}: {e['hu']}")
    nb_show(uid, body, kb, header=False)
    save_course()


def nb_tick(uid, now):
    """Дозаполняет и раскладывает записи, раз в час шлёт слово из тетради."""
    if U(uid).get("nb"):
        nb_fill_pending(uid)
        nb_push(uid, now)


def send_stage(uid):
    """Первый день этапа: что за этап и что надо выучить."""
    bot.send_message(uid, stage_text(uid))


def progress_full(uid):
    """Полный список этапа со значками: /progress."""
    lang = user_lang(uid)
    u = U(uid)
    c = u["cycle"]
    learned, claimed = set(u["learned"]), set(u["claimed"])
    credited = set(c["credited"]) if c else set()
    s = stage_index(c) if c else None
    if not c or s is None:
        return T(lang, "hub_total").format(n=len(learned), t=N_VERBS)
    plan = sorted(set(c["plan"]) | claimed)
    lines = []
    for v in plan:
        mark = "👋" if v in claimed else ("✅" if (v in learned or v in credited) else "▫️")
        lines.append(f"{mark} {VERB_COURSE[v][0]} — {v_tr(lang, v)}")
    lines += [T(lang, "hub_legend"), "", T(lang, "hub_total").format(n=len(learned), t=N_VERBS)]
    if s + 1 < len(STAGES):
        lines.append(T(lang, "hub_next").format(name=stage_name(s + 1, lang)))
    return "\n".join(lines)


PT["ru"].update({"early": "🚀 На сегодня план выполнен, открываю следующий день раньше ({k} из {m})."})
PT["uk"].update({"early": "🚀 На сьогодні план виконано, відкриваю наступний день раніше ({k} з {m})."})
PT["en"].update({"early": "🚀 Today's plan is done, opening the next day early ({k} of {m})."})
PT["ru"].update({"foot_next": "👉 Прочитай и жми «➡️ Дальше», или просто жди: следующее придёт само."})
PT["uk"].update({"foot_next": "👉 Прочитай і тисни «➡️ Далі», або просто чекай: наступне прийде саме."})
PT["en"].update({"foot_next": "👉 Read it and tap “➡️ Next”, or just wait: the next one comes by itself."})
PT["ru"].update({
    "hub_stage": "📍 Этап {s} из {S} «{name}»", "hub_review": "🔁 Повторение выученного",
    "hub_legend": "✅ выучил · 👋 знал · ▫️ впереди", "hub_test_today": "🧪 Тест сегодня: жми «➡️ Дальше»",
    "hub_test_in": "🧪 Тест через {n} дн.", "hub_total": "Всего выучено: {n} из {t}", "hub_next": "Следующий этап: «{name}»",
})
PT["uk"].update({
    "hub_stage": "📍 Етап {s} з {S} «{name}»", "hub_review": "🔁 Повторення вивченого",
    "hub_legend": "✅ вивчив · 👋 знав · ▫️ попереду", "hub_test_today": "🧪 Тест сьогодні: тисни «➡️ Далі»",
    "hub_test_in": "🧪 Тест через {n} дн.", "hub_total": "Усього вивчено: {n} з {t}", "hub_next": "Наступний етап: «{name}»",
})
PT["en"].update({
    "hub_stage": "📍 Stage {s} of {S} “{name}”", "hub_review": "🔁 Reviewing what you learned",
    "hub_legend": "✅ learned · 👋 knew · ▫️ ahead", "hub_test_today": "🧪 Test today: tap “➡️ Next”",
    "hub_test_in": "🧪 Test in {n} d", "hub_total": "Learned in total: {n} of {t}", "hub_next": "Next stage: “{name}”",
})


# ---------------------------------------------------------------- картинка Réka через Telegram
def _admin_id():
    try:
        with open(ADMIN_FILE, encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _is_admin(uid):
    adm = _admin_id()
    if adm is None:                                      # первый, кто пришлёт картинку, становится владельцем
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(ADMIN_FILE, "w", encoding="utf-8") as f:
                f.write(str(uid))
        except Exception:
            return False
        return True
    return adm == uid


SETREKA_HELP = "Пришли квадратную картинку (например 1024×1024) с подписью /setreka: фото или файл, неважно."


@bot.message_handler(commands=["setreka"])
def cmd_setreka(message):
    if _is_admin(message.from_user.id):
        bot.send_message(message.chat.id, SETREKA_HELP)


@bot.message_handler(content_types=["document", "photo"])
def on_reka_upload(message):
    global _reka_fid
    uid = message.from_user.id
    if not (message.caption or "").strip().startswith("/setreka") or not _is_admin(uid):
        if NB_ON:
            bot.send_message(message.chat.id, "Картинки я пока не читаю. Напиши слово или фразу текстом, и я положу её в тетрадь.",
                             reply_markup=nb_markup())
        return
    try:
        is_photo = getattr(message, "content_type", "") == "photo"
        fid = message.photo[-1].file_id if is_photo else message.document.file_id
        data = bot.download_file(bot.get_file(fid).file_path)
        if Image is not None:
            img = Image.open(io.BytesIO(data))
            w, h = img.size
            if abs(w - h) > max(2, w // 100):
                bot.send_message(message.chat.id, f"Картинка {w}×{h}, а нужна квадратная. " + SETREKA_HELP)
                return
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=90)
            data = buf.getvalue()
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        for ext in (".jpg", ".jpeg", ".png"):
            try:
                os.remove(os.path.join(UPLOAD_DIR, "reka" + ext))
            except OSError:
                pass
        with open(os.path.join(UPLOAD_DIR, "reka.jpg"), "wb") as f:
            f.write(data)
    except Exception as e:
        bot.send_message(message.chat.id, f"Не получилось прочитать картинку: {e}")
        return
    _reka_fid = None
    bot.send_message(message.chat.id, "Готово: новая картинка Réka сохранена.")


# ---------------------------------------------------------------- тест
def start_test(uid, chat_id):
    """Начинает тест по неделе. Возвращает текст причины, если начать нельзя."""
    lang = user_lang(uid)
    u = U(uid)
    c = u["cycle"]
    if not c or (not c["pack"]):
        return T(lang, "no_test")
    pack = list(c["pack"])
    credited = [v for v in pack if v in c["credited"]]
    unc = [v for v in pack if v not in c["credited"]]
    sample = random.sample(credited, min(CREDIT_SAMPLE, len(credited)))
    bonus = random.sample(u["claimed"], min(BONUS_MAX, len(u["claimed"])))
    asked = unc + sample
    random.shuffle(asked)
    qs = []
    for vid in asked + bonus:
        q = make_q(uid, vid, random.choice((0, 1, 2)), lang)
        q["kind"] = "bonus" if vid in bonus and vid not in asked else "pack"
        qs.append(q)
    u["test"] = {"qs": qs, "i": 0, "right": [], "wrong": [], "rest": [v for v in credited if v not in sample]}
    save_course()
    text, kb = test_view(uid)
    bot.send_message(chat_id, text, reply_markup=kb)
    return None


def test_view(uid, prefix=""):
    lang = user_lang(uid)
    t = U(uid)["test"]
    q = t["qs"][t["i"]]
    text = f"{T(lang, 'test_head').format(i=t['i'] + 1, n=len(t['qs']))}\n\n{q['prompt']}"
    if prefix:
        text = f"{prefix}\n\n{text}"
    kb = InlineKeyboardMarkup()
    for k, o in enumerate(q["opts"]):
        kb.row(InlineKeyboardButton(o, callback_data=f"ta:{t['i']}:{k}"))
    return text, kb


def check_achievements(uid):
    u = U(uid)
    total = len(u["learned"])
    new = [(n, e) for n, e in MILESTONES if total >= n and f"v{n}" not in u["ach"]]
    for n, _ in new:
        u["ach"].append(f"v{n}")
    if new:
        save_course()
    return new


def finish_test(uid, chat_id):
    lang = user_lang(uid)
    u = U(uid)
    t = u["test"]
    u["test"] = None
    c = u["cycle"]
    right = set(t["right"])
    pack_q = [q for q in t["qs"] if q["kind"] == "pack"]
    bonus_q = [q for q in t["qs"] if q["kind"] == "bonus"]
    pack_right = [q["id"] for q in pack_q if q["id"] in right]
    pack_wrong = [q["id"] for q in pack_q if q["id"] not in right]
    n, r = len(pack_q), len(pack_right)
    need = max(1, math.ceil(PASS_RATIO * n)) if n else 0
    passed = r >= need
    learned = [i for i in u["learned"] if i not in pack_wrong]       # в повторении «не вспомнил» = забыл
    for vid in pack_right + t["rest"]:
        if vid not in learned:
            learned.append(vid)
    # «знаю»: подтверждённые идут в выученные, неподтверждённые возвращаются в программу
    bonus_ids = {q["id"] for q in bonus_q}
    bonus_right = [i for i in bonus_ids if i in right]
    bonus_bad = [i for i in bonus_ids if i not in right]
    for vid in u["claimed"]:
        if vid in bonus_ids and vid in bonus_bad:
            continue
        if vid not in learned:
            learned.append(vid)
    u["claimed"] = []
    u["learned"] = sorted(learned)
    lines = [T(lang, "pass" if passed else "fail").format(r=r, n=n, need=need)]
    if bonus_q:
        lines.append(T(lang, "bonus_ok").format(n=len(bonus_right)))
        if bonus_bad:
            lines.append(T(lang, "bonus_bad").format(n=len(bonus_bad)))
    if pack_wrong:
        lines.append(T(lang, "wrong_list"))
        lines += [f"• {VERB_COURSE[i][0]} — {v_tr(lang, i)}" for i in pack_wrong]
    if c and c.get("review"):
        new_cycle(uid)
        lines.append(T(lang, "next_review"))
    elif passed:
        new_cycle(uid, carry=pack_wrong)
        lines.append(T(lang, "next_review" if u["cycle"]["review"] else "next_new"))
    else:
        new_cycle(uid, carry=pack_wrong, repeat=True)
        lines.append(T(lang, "next_repeat").format(n=len(pack_wrong)))
    if u["day"]:
        u["day"]["frames"] = []                         # сегодня больше ничего не шлём
        u["day"]["state"] = "done"
    save_course()
    bot.send_message(chat_id, "\n".join(lines))


# ---------------------------------------------------------------- прогресс, настройки, онбординг
def progress_text(uid):
    lang = user_lang(uid)
    u = U(uid)
    learned = set(u["learned"])
    c = u["cycle"]
    lines = [T(lang, "progress"), ""]
    if c:
        s = stage_index(c)
        if s is not None:
            lines.append(stage_line(uid))
            lines.append(T(lang, "stage_goal").format(goal=stage_goal(s, lang)))
            left = [v for v in c["plan"] if v not in learned]
            lines.append(T(lang, "stage_left").format(n=len(left)))
            if c["state"] == "test":
                lines.append(T(lang, "test_soon"))
            else:
                lines.append(T(lang, "test_in").format(n=max(1, c["max_days"] - c["days"] + 1)).capitalize())
            if s + 1 < len(STAGES):
                lines.append(T(lang, "stage_next").format(name=stage_name(s + 1, lang)))
            else:
                lines.append(T(lang, "stage_last"))
        else:
            lines.append(stage_line(uid))
    lines += ["", T(lang, "learned").format(n=len(learned), t=N_VERBS)]
    nxt = next((m for m, _ in MILESTONES if m > len(learned)), None)
    lines.append(T(lang, "next_ach").format(n=nxt - len(learned)) if nxt else T(lang, "all_ach"))
    lines += ["", T(lang, "map")]
    cur = stage_index(c) if c else 0
    for si, st in enumerate(STAGES):
        ids = range(si * PACK, min(N_VERBS, (si + 1) * PACK))
        k = sum(1 for i in ids if i in learned)
        if k == len(ids):
            mark = "✅"
        elif cur is None or si == cur:
            mark = "📍"
        else:
            mark = "🔒" if si > (cur or 0) else "📍"
        lines.append(f"{mark} {si + 1}. {stage_name(si, lang)}: {k}/{len(ids)}")
    got = [e for m, e in MILESTONES if len(learned) >= m]
    if got:
        lines += ["", " ".join(got)]
    return "\n".join(lines)


def settings_view(uid):
    lang = user_lang(uid)
    u = U(uid)
    a, b = window(uid)
    text = T(lang, "settings").format(n=u["pace"], a=a, b=b) + f"\n{T(lang, 'intensity')}: {INTENSITY.get(u['inten'], 9)}"
    kb = InlineKeyboardMarkup()
    kb.row(*[InlineKeyboardButton(("• " if u["pace"] == n else "") + T(lang, "pace_btn").format(n=n),
                                  callback_data=f"st:pace:{n}") for n in range(PACE_MIN, PACE_MAX + 1)])
    kb.row(*[InlineKeyboardButton(("• " if u["win"] == k else "") + f"{T(lang, 'win_' + k)} {w[0]}–{w[1]}",
                                  callback_data=f"st:win:{k}") for k, w in WINDOWS.items()])
    kb.row(*[InlineKeyboardButton(("• " if u["inten"] == k else "") + T(lang, "int_" + k),
                                  callback_data=f"st:int:{k}") for k in INTENSITY])
    kb.row(InlineKeyboardButton(T(lang, "btn_toggle_on" if u["next_btn"] else "btn_toggle_off"), callback_data="st:btn:x"))
    kb.row(InlineKeyboardButton(T(lang, "btn_tidy_on" if u["tidy"] else "btn_tidy_off"), callback_data="st:tidy:x"))
    return text, kb


def ob_markup(uid):
    lang = user_lang(uid)
    u = U(uid)
    p = u["page"]
    ids = list(range(p * PACK, min(N_VERBS, (p + 1) * PACK)))
    kb = InlineKeyboardMarkup()
    for i in range(0, len(ids), 2):
        kb.row(*[InlineKeyboardButton(("✅ " if vid in u["marked"] else "") + VERB_COURSE[vid][0],
                                      callback_data=f"ob:t:{vid}") for vid in ids[i:i + 2]])
    row = []
    if (p + 1) * PACK < N_VERBS:
        row.append(InlineKeyboardButton(T(lang, "ob_more"), callback_data="ob:pg"))
    row.append(InlineKeyboardButton(T(lang, "ob_done"), callback_data="ob:done"))
    kb.row(*row)
    return kb


def start_onboarding(uid, chat_id=None):
    if NB_ON:
        nb_start(uid, chat_id or uid)
        return
    lang = user_lang(uid)
    u = U(uid)
    u["setup"], u["marked"], u["page"] = "onb", [], 0
    save_course()
    bot.send_message(chat_id or uid, T(lang, "ob_hi").format(kao=random.choice(KAO_HAPPY)), reply_markup=ob_markup(uid))


def resume_onboarding(uid, chat_id):
    """Знакомство прервалось (например, бот перезапускался): показываем текущий экран, отметки сохраняются."""
    u = U(uid)
    if NB_ON or u["setup"] != "onb":
        start_onboarding(uid, chat_id)
        return
    bot.send_message(chat_id, T(user_lang(uid), "ob_hi").format(kao=random.choice(KAO_HAPPY)), reply_markup=ob_markup(uid))


def pace_markup(lang, prefix):
    kb = InlineKeyboardMarkup()
    kb.row(*[InlineKeyboardButton(T(lang, "pace_rec" if n == PACE_DEFAULT else "pace_btn").format(n=n),
                                  callback_data=f"{prefix}:{n}") for n in range(PACE_MIN, PACE_MAX + 1)])
    return kb


def finish_setup(uid, pace):
    """Конец знакомства: создаём первую неделю и сразу присылаем первые глаголы."""
    lang = user_lang(uid)
    u = U(uid)
    u["pace"] = pace
    u["claimed"] = sorted(set(u["marked"]))
    u["setup"] = "ready"
    u["cycle"] = None
    save_course()
    new_cycle(uid)
    now = budapest_now()
    day = build_day(uid, now.date())
    now_min = now.hour * 60 + now.minute
    late = [n for n, m in day["frames"] if m <= now_min and n not in ("intro", "stage")]
    day["sent"] = late + ["intro", "stage"]
    day["skip"] = late                                 # эти шаги не пропадут: их отдаст «Дальше»
    save_course()
    u["kb_sent"] = True
    bot.send_message(uid, T(lang, "ob_go"))
    if day["frames"] and day["frames"][0][0] == "stage":
        send_stage(uid)
    send_intro(uid)


# ---------------------------------------------------------------- обработчики кнопок
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("ob:"))
def on_onboarding(call):
    uid = call.from_user.id
    lang = user_lang(uid)
    try:
        u = U(uid)
        if u["setup"] != "onb":
            bot.answer_callback_query(call.id, T(lang, "stale"))
            return
        parts = call.data.split(":")
        chat_id, mid = call.message.chat.id, call.message.message_id
        if parts[1] == "t":
            vid = int(parts[2])
            if vid in u["marked"]:
                u["marked"].remove(vid)
            else:
                u["marked"].append(vid)
            save_course()
            bot.edit_message_reply_markup(chat_id, mid, reply_markup=ob_markup(uid))
        elif parts[1] == "pg":
            u["page"] += 1
            save_course()
            bot.edit_message_reply_markup(chat_id, mid, reply_markup=ob_markup(uid))
        elif parts[1] == "done":
            bot.edit_message_reply_markup(chat_id, mid, reply_markup=None)
            bot.send_message(chat_id, T(lang, "ob_pace"), reply_markup=pace_markup(lang, "ob:pace"))
        elif parts[1] == "pace":
            bot.edit_message_reply_markup(chat_id, mid, reply_markup=None)
            finish_setup(uid, max(PACE_MIN, min(PACE_MAX, int(parts[2]))))
        bot.answer_callback_query(call.id)
    except Exception as e:
        print(f"Ошибка знакомства: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("kn:"))
def on_know(call):
    """«Знаю»: глагол уходит из рассылки (проверим в тесте), на его место приходит следующий."""
    uid = call.from_user.id
    lang = user_lang(uid)
    try:
        u = U(uid)
        vid = int(call.data.split(":")[1])
        day, c = u["day"], u["cycle"]
        if not day or day["date"] != budapest_now().date().isoformat() or vid not in day["ids"]:
            bot.answer_callback_query(call.id, T(lang, "stale"))
            return
        pos = day["ids"].index(vid)
        if vid not in u["claimed"]:
            u["claimed"].append(vid)
        if c and vid in c["pack"]:
            c["pack"].remove(vid)
        taken = set(day["ids"]) | set(c["pack"] if c else []) | set(c["plan"] if c else [])
        repl = next((i for i in queue(uid) if i not in taken), None)
        if repl is not None and c is not None:
            day["ids"][pos] = repl
            c["pack"].append(repl)
        else:
            day["ids"].remove(vid)
        save_course()
        bot.answer_callback_query(call.id, T(lang, "know_ok"))
        if day["ids"]:
            bot.edit_message_text(intro_text(uid), call.message.chat.id, call.message.message_id,
                                  reply_markup=intro_markup(uid))
    except Exception as e:
        print(f"Ошибка «знаю»: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("pc:"))
def on_pace(call):
    uid = call.from_user.id
    lang = user_lang(uid)
    try:
        u = U(uid)
        u["pace"] = max(PACE_MIN, min(PACE_MAX, u["pace"] + (1 if call.data == "pc:up" else -1)))
        save_course()
        bot.answer_callback_query(call.id, T(lang, "pace_up").format(n=u["pace"]))
    except Exception as e:
        print(f"Ошибка темпа: {e}")


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("qz:"))
def on_quiz(call):
    uid = call.from_user.id
    lang = user_lang(uid)
    try:
        u = U(uid)
        _, vid_s, k_s = call.data.split(":")
        vid, k = int(vid_s), int(k_s)
        q = ((u["day"] or {}).get("q") or {}).get(str(vid))
        if not q or q["done"] or not 0 <= k < len(q["opts"]):
            bot.answer_callback_query(call.id, T(lang, "stale"))
            return
        q["done"] = True
        right = k == q["ans"]
        c = u["cycle"]
        if right and c and vid in c["pack"] and vid not in c["credited"]:
            c["credited"].append(vid)
        save_course()
        correct = q["opts"][q["ans"]]
        head = f"✅ {correct}" if right else f"❌ {q['opts'][k]} → ✅ {correct}"
        bot.answer_callback_query(call.id, "✅" if right else "❌")
        bot.edit_message_text(f"{head}\n\n{card_line(lang, vid)}", call.message.chat.id, call.message.message_id,
                              reply_markup=audio_markup_v(vid))
    except Exception as e:
        print(f"Ошибка мини-вопроса: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


@bot.callback_query_handler(func=lambda c: c.data == "ts:go")
def on_test_go(call):
    uid = call.from_user.id
    try:
        all_users.add(uid)
        reason = start_test(uid, call.message.chat.id)
        bot.answer_callback_query(call.id, reason, show_alert=bool(reason))
    except Exception as e:
        print(f"Ошибка запуска теста: {e}")


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("ta:"))
def on_test_answer(call):
    uid = call.from_user.id
    lang = user_lang(uid)
    try:
        u = U(uid)
        _, i_s, k_s = call.data.split(":")
        i, k = int(i_s), int(k_s)
        t = u["test"]
        if not t or t["i"] != i or not 0 <= k < len(t["qs"][i]["opts"]):
            bot.answer_callback_query(call.id, T(lang, "stale"))
            return
        q = t["qs"][i]
        right = k == q["ans"]
        (t["right"] if right else t["wrong"]).append(q["id"])
        t["i"] += 1
        correct = q["opts"][q["ans"]]
        line = f"✅ {correct}" if right else f"❌ {q['opts'][k]} → ✅ {correct}"
        save_course()
        bot.answer_callback_query(call.id, "✅" if right else "❌")
        chat_id, mid = call.message.chat.id, call.message.message_id
        if t["i"] >= len(t["qs"]):
            bot.edit_message_text(line, chat_id, mid)
            finish_test(uid, chat_id)
        else:
            text, kb = test_view(uid, line)
            bot.edit_message_text(text, chat_id, mid, reply_markup=kb)
    except Exception as e:
        print(f"Ошибка ответа в тесте: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("st:"))
def on_settings(call):
    uid = call.from_user.id
    try:
        u = U(uid)
        _, kind, val = call.data.split(":")
        if kind == "pace":
            u["pace"] = max(PACE_MIN, min(PACE_MAX, int(val)))
        elif kind == "win" and val in WINDOWS:
            u["win"] = val
        elif kind == "int" and val in INTENSITY:
            u["inten"] = val
        elif kind == "tidy":
            u["tidy"] = not u["tidy"]
        elif kind == "btn":
            u["next_btn"] = not u["next_btn"]
        save_course()
        text, kb = settings_view(uid)
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=kb)
        bot.answer_callback_query(call.id)
    except Exception as e:
        print(f"Ошибка настроек: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("au:"))
def on_audio(call):
    try:
        _, tag, idx = call.data.split(":")
        v = VERB_COURSE[int(idx)]
        text = {"v": f"{v[0]}. {v[1]}. {v[2]}.", "e": v[5]}.get(tag)
        if text is None:
            bot.answer_callback_query(call.id)
        elif send_speech(call.message.chat.id, text):
            bot.answer_callback_query(call.id)
        else:
            bot.answer_callback_query(call.id, audio_fail_text(user_lang(call.from_user.id)))
    except Exception as e:
        print(f"Ошибка озвучки: {e}")
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass


_OLD_PREFIXES = ("wq:", "nq:", "ls:", "rs:", "rv:", "tt:", "tq:", "md:")


@bot.callback_query_handler(func=lambda c: c.data in ("wn", "nn", "pf") or (c.data or "").startswith(_OLD_PREFIXES))
def on_old_buttons(call):
    """Кнопки из сообщений прежних версий бота."""
    try:
        bot.answer_callback_query(call.id, T(user_lang(call.from_user.id), "old_btn"), show_alert=True)
    except Exception:
        pass


# ---------------------------------------------------------------- команды
@bot.message_handler(commands=["progress"])
def cmd_progress(message):
    uid = message.from_user.id
    all_users.add(uid)
    if U(uid)["setup"] != "ready":
        start_onboarding(uid, message.chat.id)
        return
    bot.send_message(message.chat.id, progress_full(uid))


@bot.message_handler(commands=["settings", "modes"])
def cmd_settings(message):
    uid = message.from_user.id
    all_users.add(uid)
    text, kb = settings_view(uid)
    bot.send_message(message.chat.id, text, reply_markup=kb)


@bot.message_handler(commands=["test"])
def cmd_test(message):
    uid = message.from_user.id
    all_users.add(uid)
    reason = start_test(uid, message.chat.id)
    if reason:
        bot.send_message(message.chat.id, reason)


@bot.message_handler(commands=["today"])
def cmd_today(message):
    uid = message.from_user.id
    all_users.add(uid)
    lang = user_lang(uid)
    day = U(uid)["day"]
    if day and day["date"] == budapest_now().date().isoformat() and day["state"] == "deliver" and day["ids"]:
        send_intro(uid)
    elif day and day["state"] in ("test",):
        bot.send_message(uid, T(lang, "today_test"))
    else:
        bot.send_message(uid, T(lang, "today_none").format(h=window(uid)[0]))


@bot.message_handler(commands=["drill"])
def cmd_drill(message):
    uid = message.from_user.id
    all_users.add(uid)
    data = active_trainings.get(uid)
    if not data or data.get("lang") not in LANGUAGES:
        cmd_start(message)
        return
    lang = data["lang"]
    bot.send_message(message.chat.id, T(lang, "drill_hint"), reply_markup=get_verbs_keyboard(lang, data.get("recent", [])))


# ---------------------------------------------------------------- расписание
def ensure_meme(uid, day):
    """День, составленный до обновления, не знает про фразу недели: добавляем её шагом перед итогом."""
    c = U(uid)["cycle"]
    if not (MEMES and day and c and day.get("state") == "deliver" and not c.get("review")):
        return
    names = [n for n, _m in day["frames"]]
    if "meme" in names:
        return
    pos = names.index("recap") if "recap" in names else len(names)
    minute = day["frames"][pos][1] if pos < len(day["frames"]) else (day["frames"][-1][1] if day["frames"] else 0)
    day["frames"].insert(pos, ["meme", minute])
    save_course()


@bot.message_handler(commands=["phrase", "meme"])
def cmd_phrase(message):
    uid = message.from_user.id
    all_users.add(uid)
    if NB_ON:
        cmd_tetrad(message)
        return
    if U(uid)["setup"] != "ready":
        resume_onboarding(uid, message.chat.id)
        return
    if not MEMES:
        bot.send_message(uid, "Фраз недели пока нет: файл meme_imgs.py не загружен рядом с bot.py.")
        return
    if U(uid)["cycle"] is None:
        new_cycle(uid)
    send_meme(uid)


def tick_user(uid, now):
    lang = user_lang(uid)
    u = U(uid)
    if NB_ON:
        nb_tick(uid, now)
        return
    today = now.date()
    now_min = now.hour * 60 + now.minute
    if u["setup"] is None:
        if active_trainings.get(uid, {}).get("lang") and not u.get("prompted") and now_min >= 9 * 60:
            u["prompted"] = True
            start_onboarding(uid)
        return
    if u["setup"] != "ready":
        return
    if u["test"]:
        return                                    # идёт тест: карточки дня его не перебивают
    a, _b = window(uid)
    day = u["day"]
    if (not day or day["date"] != today.isoformat()) and now_min >= a * 60:
        day = build_day(uid, today)
    if not day:
        return
    ensure_meme(uid, day)
    for name, minute in list(day["frames"]):
        if name in day["sent"] or now_min < minute:
            continue
        day["sent"].append(name)
        save_course()
        if now_min - minute > CATCHUP and name not in ("intro", "testday"):
            day.setdefault("skip", []).append(name)   # опоздавшее не сыплем, но «Дальше» его отдаст
            continue
        pre = step_prefix(uid, day, name)
        if pre:
            _prefix[uid] = pre
        day_message(uid, name)


def scheduler_tick(now):
    tidy_sweep_voices()
    known = set(all_users)
    for k in list(_store):                      # users.json мог пропасть при редеплое: берём ещё и тех, у кого есть тетрадь
        try:
            known.add(int(k))
        except ValueError:
            pass
    for uid in sorted(known):
        _ui.lang = "ru"
        try:
            tick_user(uid, now)
        except Exception as e:
            print(f"Ошибка расписания {uid}: {e}")
        time.sleep(0.02)


def daily_reminders_loop():
    while True:
        try:
            scheduler_tick(budapest_now())
        except Exception as e:
            print(f"Ошибка планировщика: {e}")
        time.sleep(20)


# обработчик «всё остальное» обязан быть последним: telebot берёт первый подходящий
@bot.message_handler(func=lambda message: True)
def handle_all_messages(message):
    if not message.text:
        return

    user_id = message.from_user.id
    all_users.add(user_id)
    text = message.text.strip()
    _ui.lang = "ru"

    # --- выбор языка
    if NB_ON and (user_id not in active_trainings or active_trainings[user_id].get("lang") is None):
        if U(user_id).get("nb") and U(user_id)["nb"].get("items"):
            active_trainings[user_id] = {"lang": "ru", "step": 0, "recent": []}
            save_users()
        else:
            nb_start(user_id, message.chat.id)                            # нового пользователя сначала просим выбрать язык
            return
    if (
        user_id not in active_trainings
        or active_trainings[user_id].get("lang") is None
    ):
        selected_lang = "ru"
        for code, info in LANGUAGES.items():
            if text == info["name"]:
                selected_lang = code
                break

        new_state(user_id, selected_lang)
        start_onboarding(user_id, message.chat.id)
        return

    data = active_trainings[user_id]
    lang = data["lang"]
    l_data = LANGUAGES.get(lang, LANGUAGES["ru"])
    recent = data.setdefault("recent", [])

    # --- кнопка выхода
    if text in EXIT_BTNS:
        exit_to_menu(message.chat.id, user_id)
        return

    # --- знакомство не закончено: любое слово возвращает к нему, а не к болтовне (она стёрла бы вопрос)
    if U(user_id)["setup"] != "ready" and "verb" not in data and text not in (CARDS_BTN,):
        resume_onboarding(user_id, message.chat.id)
        return

    # --- кнопка «Дальше», слово «дальше» и короткое «ок»/«да»: всё это значит «продолжаем»
    word = re.sub(r"[^\w+]", "", text.lower())
    if not NB_ON and (text.replace("\ufe0f", "") in NEXT_BTNS or word in NEXT_WORDS) and "verb" not in data:
        go_next(user_id, message.chat.id)
        return

    # --- тетрадь: любой текст это запись
    if NB_ON and "verb" not in data:
        if text.startswith("/"):
            nb_user(user_id)["lq"] = None
            nb_next(user_id, message.chat.id)          # любая старая команда ведёт в тетрадь
        elif nb_user(user_id).get("ui") is None:
            nb_ask_lang(user_id, message.chat.id)          # новый пользователь пишет раньше, чем выбрал язык
        elif nb_edit_typed(user_id, message.chat.id, text):
            pass
        elif nb_lq_typed(user_id, message.chat.id, text):
            pass                                        # идёт проверка выученных
        elif nb_gram_typed(user_id, message.chat.id, text):
            pass
        elif nb_test_typed(user_id, message.chat.id, text):
            pass                                        # идёт тест: текст это ответ, а не новая запись
        else:
            nb_add(user_id, message.chat.id, text, message.message_id)
        return

    # --- игра с картинками
    if text == CARDS_BTN:
        start_cards(message.chat.id, user_id)
        return

    # --- выбор глагола
    if "verb" not in data:
        found = find_verb(text)
        if not found:
            send_reka_ai(
                message.chat.id, user_id, text, lang,
                reply_markup=main_keyboard(lang, user_id),
            )
            return

        data["verb"] = found
        data["steps"] = build_steps(found[0], l_data)
        data["step"] = 1
        question = make_question(l_data, lang, data["steps"], 1, found)
        hint = hint_for(data["steps"][0], found[0], found[3])
        send_reply(message.chat.id, question, hint, exit_keyboard(lang))
        return

    # --- проверка ответа
    verb = data["verb"]
    hu, ru, en, inf = verb
    steps = data["steps"]
    step = data["step"]
    key = steps[step - 1]

    # --- кнопка 🔊: произносим текущий ответ (тот же, что под спойлером)
    if text == AUDIO_BTN:
        if not send_speech(message.chat.id, hint_for(key, hu, inf)):
            bot.send_message(message.chat.id, audio_fail_text(lang))
        return

    answers = answers_for(key, hu, inf)

    user_text = norm(text)
    if key != "q":
        user_text = strip_pronoun(user_text)

    if user_text in [norm(a) for a in answers]:
        step += 1
        data["step"] = step

        if step > len(steps):
            # глагол пройден целиком
            data.pop("verb", None)
            data.pop("steps", None)
            data["step"] = 0
            recent.append(hu)
            data["recent"] = recent[-RECENT_LIMIT:]
            send_reka_chat(message.chat.id, lang)
            time.sleep(1.0)
            bot.send_message(
                message.chat.id,
                f"{random.choice(KAO_DONE)} {l_data['finish']}",
                reply_markup=get_verbs_keyboard(lang, data["recent"]),
            )
        else:
            if step % 2 == 0:
                praise = f"{l_data['correct']} {random.choice(KAO_HAPPY)}"
            else:
                praise = f"{l_data['fire']} {random.choice(KAO_GREAT)}"
            question = make_question(l_data, lang, steps, step, verb)
            hint = hint_for(steps[step - 1], hu, inf)
            send_reply(message.chat.id, f"{praise}\n\n{question}", hint, exit_keyboard(lang))
    else:
        retry_text = (
            f"{random.choice(KAO_SAD)} "
            + l_data["retry"].format(v=verb_name(lang, ru, en))
        )
        send_reply(message.chat.id, retry_text, hint_for(key, hu, inf), exit_keyboard(lang))


try:   # меню команд (кнопка «/» рядом с полем ввода)
    from telebot.types import BotCommand
    if NB_ON:
        bot.set_my_commands([BotCommand("tetrad", "📚 Notebook"), BotCommand("last", "🕘 Last word")])
        bot.set_my_commands([BotCommand("tetrad", "📚 Тетрадь"), BotCommand("last", "🕘 Последнее слово")], language_code="ru")
    else:
      bot.set_my_commands([
        BotCommand("today", "Глаголы дня"),
        BotCommand("test", "Тест недели"),
        BotCommand("settings", "Темп и время"),
        BotCommand("drill", "Прописи: глагол по формам"),
        BotCommand("cards", "Игра с картинками"),
    ])
except Exception as e:
    print(f"Не удалось задать меню команд: {e}")

print(f"Данные лежат в: {DATA_DIR} (пользователей в файле: {len(_store)}). Если после каждого обновления бота это число 0, нужен постоянный диск (Volume).")
try:
    _probe = os.path.join(DATA_DIR, ".probe")
    with open(_probe, "w") as _f:
        _f.write("ok")
    print(f"Проверка записи в {DATA_DIR}: OK")
except Exception as _e:
    print(f"ОШИБКА: в {DATA_DIR} писать нельзя ({_e}). Задай переменную RAILWAY_RUN_UID=0 и перезапусти.")
try:
    print("Файлы в папке данных:", {n: os.path.getsize(os.path.join(DATA_DIR, n)) for n in os.listdir(DATA_DIR) if os.path.isfile(os.path.join(DATA_DIR, n))})
    print("Записей в тетрадях:", sum(len((u.get("nb") or {}).get("items") or []) for u in _store.values()))
except Exception as _e:
    print(f"Не удалось прочитать папку данных: {_e}")
threading.Thread(target=daily_reminders_loop, daemon=True).start()

print(f"Фраз недели загружено: {len(MEMES)}" + ("" if MEMES else " (нет meme_imgs.py рядом с bot.py)"))
print("Река запущена...")

while True:
    try:
        bot.infinity_polling(timeout=60, long_polling_timeout=60)
    except Exception as e:
        print(f"Ошибка: {e}")
        time.sleep(5)

