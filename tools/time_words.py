"""Read the times members write in French, Spanish, Greek, Japanese and Chinese.

``parsedatetime`` only knows English, and it skips the words it does not know:
"demain à 18h" came out as "18h", so a reminder was set in 18 hours. This module
reads the usual forms of the languages the bot is translated into, and says
so (:class:`Unsure`) when a text is only half understood. English and the short
form (``2h``, ``1d12h``) stay with ``tools/time.py``.

The words of these languages hardly overlap (Japanese and Chinese share a few, with
the same meaning), so nothing here needs to know which one the member speaks. No I/O and no clock: ``now`` is always passed in,
in the member's own time zone.
"""

import collections
import datetime
import re
import unicodedata
from typing import NamedTuple, Optional

from dateutil.relativedelta import relativedelta

UTC = datetime.timezone.utc
# How far back a time is looked for at the END of a message.
_TAIL = 80


class Unsure(ValueError):
    """The text holds a time, but not one that can be read without guessing."""


class Found(NamedTuple):
    dt: datetime.datetime
    begin: int
    end: int
    # True when a time zone was needed ("at 18:00"), False for a plain delay.
    clock: bool
    # What was written: FULL, or only a DAY ("demain") or a CLOCK ("à 18h").
    kind: str


FULL, DAY, CLOCK = "full", "day", "clock"


_SAME = {"’": "'", "ς": "σ"}


def _base(char):
    if unicodedata.category(char) == "No":
        return char  # "½" is not a 1
    return _SAME.get(char) or unicodedata.normalize("NFKD", char)[0]


def _plain(text):
    """Lowercase without accents, ONE character for each character of ``text``,
    so a position in the result is a position in the text."""
    return "".join(_base(char.lower()[0]) for char in text)


def _re(pattern):
    # Spaces are never given back: a message made of a thousand of them would
    # otherwise be tried in every possible split.
    for loose in (r"\s*", r"\s+"):
        pattern = pattern.replace(loose, loose + "+")
    return re.compile("".join(map(_base, pattern)), re.VERBOSE)


def _table(*rows):
    return {_plain(word): value for value, words in rows for word in words.split()}


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

_UNITS = _table(
    ("seconds", "seconde secondes segundo segundos δευτερόλεπτο δευτερόλεπτα"),
    ("minutes", "min mins mn minute minutes minuto minutos λεπτό λεπτά"),
    ("hours", "h heure heures hora horas ώρα ώρες"),
    ("days", "j jour jours día días ημέρα ημέρες μέρα μέρες"),
    ("weeks", "sem semaine semaines semana semanas εβδομάδα εβδομάδες"),
    ("months", "mois mes meses μήνα μήνες"),
    ("years", "an ans année années año años χρόνο χρόνια"),
)
# Counted in real time; the others move the date and keep the hour.
_REAL = {"seconds", "minutes", "hours"}
_WEEKDAYS = _table(
    (0, "lundi lunes δευτέρα"),
    (1, "mardi martes τρίτη"),
    (2, "mercredi miércoles τετάρτη"),
    (3, "jeudi jueves πέμπτη"),
    (4, "vendredi viernes παρασκευή"),
    (5, "samedi sábado σάββατο"),
    (6, "dimanche domingo κυριακή"),
)
_MONTHS = _table(
    (1, "janvier enero ιανουαρίου γενάρη"),
    (2, "février febrero φεβρουαρίου φλεβάρη"),
    (3, "mars marzo μαρτίου μάρτη"),
    (4, "avril abril απριλίου απρίλη"),
    (5, "mai mayo μαΐου μάη"),
    (6, "juin junio ιουνίου ιούνη"),
    (7, "juillet julio ιουλίου ιούλη"),
    (8, "août agosto αυγούστου"),
    (9, "septembre septiembre setiembre σεπτεμβρίου σεπτέμβρη"),
    (10, "octobre octubre οκτωβρίου οκτώβρη"),
    (11, "novembre noviembre νοεμβρίου νοέμβρη"),
    (12, "décembre diciembre δεκεμβρίου δεκέμβρη"),
)
_DAYS = _table(
    (0, "aujourd'hui hoy σήμερα"),
    (1, "demain mañana αύριο"),
    (2, "après-demain pasado-mañana μεθαύριο"),
)
# Part of the day -> the time meant when no hour is given.
_PART_HOURS = {"morning": 9, "noon": 12, "afternoon": 15, "dusk": 17, "night": 20}
_PARTS = _table(
    ("am", "am πμ 午前"),
    ("pm", "pm μμ 午後"),
    ("dawn", "madrugada"),
    ("morning", "matin mat mañana πρωί 朝"),
    ("noon", "midi mediodía μεσημέρι 昼"),
    ("afternoon", "après-midi tarde απόγευμα"),
    ("dusk", "夕方"),
    ("night", "soir noche βράδυ απόψε 夜 今夜 今晩"),
)


# Counts said in words, 2 and up ("un" and its forms are in the patterns).
_COUNTS = _table(
    (2, "deux dos δύο"), (3, "trois tres τρεις τρία"), (4, "quatre cuatro τέσσερις τέσσερα"),
    (5, "cinq cinco πέντε"), (6, "six seis έξι"), (7, "sept siete επτά εφτά"),
    (8, "huit ocho οκτώ οχτώ"), (9, "neuf nueve εννέα εννιά"), (10, "dix diez δέκα"),
    (15, "quinze quince δεκαπέντε"), (20, "vingt veinte είκοσι"), (30, "trente treinta τριάντα"),
)


def _any(table):
    words = sorted(table, key=len, reverse=True)
    return "(?:" + "|".join(re.escape(w).replace(r"\-", r"[\s-]?") for w in words) + ")"


def _value(table, word):
    """The entry of a matched word, spelled "apres-midi", "apres midi" or "apresmidi"."""
    word = re.sub(r"[\s-]+", "", word)
    return next(value for key, value in table.items() if key.replace("-", "") == word)


_SEP = _re(r"\s*,?\s*")
_MARK = r"(?:(?P<free>a\s+las?|sobre\s+las?|στις|στη|κατα\s+τις)|(?:a|vers)(?:\s+les)?)\s+"

_DURATION_IN = _re(r"(?:dans|d'ici|en|dentro\s+de|σε|μετα\s+απο)\s+")
_HALF_HOUR = _re(
    r"(?:(?P<half>(?:une\s+)?demi[\s-]?heure|media\s+hora|μιση\s+ωρα)"
    r"|(?:un\s+)?(?:quart\s+d'heure|cuarto\s+de\s+hora))(?!\w)"
)
_ITEM = _re(
    r"(?P<n>[0-9]{1,4}|(?:une?|una?|μια|ενα|εναν|" + _any(_COUNTS) + r")(?=\s))\s*"
    r"(?:h(?P<m>[0-9]{2})(?:\s?mi?n)?|(?P<unit>" + _any(_UNITS) + r"))(?!\w)"
)
_AND = _re(r"\s*(?:,|(?:et|y|και)(?!\w))?\s*")
_AND_HALF = _re(r"\s+(?:et\s+demie?|y\s+medi[ao]|και\s+μιση?)(?!\w)")

_AM_PM = r"(?:[ap]m|[ap]\.\s?m\.?|[πμ]μ|[πμ]\.\s?μ\.?)"
_CLOCK = _re(
    r"(?P<mark>" + _MARK + r")?(?P<h>[0-9]{1,2})"
    r"(?:(?P<word>\s*(?:hs|h|heures?|horas?))"
    r"(?:(?:(?<=h)|(?:(?<=\sh)|(?<=heure)|(?<=heures))\s)(?P<m1>[0-9]{2})(?:\s?mi?n)?)?"
    r"|:(?P<m2>[0-9]{2})(?P<hh>\s?hs?(?!\w))?|\.(?P<m3>[0-9]{2}))?"
    r"(?:\s*(?P<ap>" + _AM_PM + r"))?(?!\w|[:.,/-][0-9])"
    r"(?:\s*(?:(?:de|por|en)\s+la\s+|(?:(?:du|del|al|το)\s+|de\s+l')?(?!mañana))"
    r"(?P<part>matin|mat|midi|apres[\s-]?midi|soir|mañana|madrugada|mediodia|tarde|noche"
    r"|πρωι|μεσημερι|απογευμα|βραδυ)(?!\w))?"
)
_NOON = _re(r"(?:a\s+|al\s+|το\s+)?(?:midi|mediodia|μεσημερι)(?!\w)")
_MIDNIGHT = _re(r"(?:a\s+(?:la\s+)?|τα\s+)?(?:minuit|medianoche|μεσανυχτα)(?!\w)")

_THIS = _re(
    r"(?:(?:ce|cet|esta|este)\s+(?P<part>matin|midi|apres[\s-]?midi|soir|manana|tarde|noche)|(?P<now>αποψε))(?!\w)"
)
_NAMED_DAY = _re(
    r"(?P<day>" + _any(_DAYS) + r")(?!\w)"
    r"(?:\s+(?:(?:por|a|en)\s+)?(?:(?:la|le|el|το)\s+)?(?P<part>"
    r"matin|midi|apres[\s-]?midi|soir|manana|mediodia|tarde|noche|πρωι|μεσημερι|απογευμα|βραδυ)(?!\w))?"
)
_WEEKDAY = _re(
    r"(?:(?:le|ce|el|este|proximo|την|τη|το)\s+)*(?P<day>" + _any(_WEEKDAYS) + r")(?!\w)"
    r"(?:\s+(?:prochain|proximo|qui\s+vient|que\s+viene)(?!\w))?"
    r"(?:\s+(?:(?:por|en)\s+la\s+|το\s+)?(?P<part>"
    r"matin|midi|apres[\s-]?midi|soir|manana|tarde|noche|πρωι|μεσημερι|απογευμα|βραδυ)(?!\w))?"
)
_NEXT = _re(r"prochain|proximo|vient|viene")
_DATE = _re(
    r"(?:(?:le|el|στις|την)\s+)?(?P<d>[0-9]{1,2})(?:er|o|η)?\s+(?:de\s+)?"
    r"(?P<month>" + _any(_MONTHS) + r")(?:\s+(?:del?\s+|του\s+)?(?P<y>[0-9]{4}))?(?!\w)"
)
_NUMERIC_DATE = _re(
    r"(?P<art>(?:le|el|στις)\s+)?(?P<d>[0-9]{1,2})/(?P<mo>[0-9]{1,2})(?:/(?P<y>[0-9]{4}|[0-9]{2}))?(?![^\W\u4e00-\u9fff]|/)"
)
_MONTH_DAY = _re(r"(?:le|el|στις)\s+(?P<d>[0-9]{1,2})(?:er)?(?=\s*,?\s*(?:a|vers|στις)\s)")

_JA_DELAY = _re(
    r"(?=[0-9])(?:(?P<years>[0-9]{1,3})年)?(?:(?P<months>[0-9]{1,3})[かヶカヵケ]月)?"
    r"(?:(?P<weeks>[0-9]{1,3})週間)?(?:(?P<days>[0-9]{1,4})日)?"
    r"(?:(?P<hours>[0-9]{1,4})時間(?P<half>半)?)?(?:(?P<minutes>[0-9]{1,4})分)?後に?"
)
_JA_DAY = _re(
    r"(?:(?P<two>明後日|あさって)|(?P<one>明日|あした)|(?P<night>今夜|今晩)|(?P<zero>今日)"
    r"|(?P<next>来週[\sの]*)?(?P<week>[月火水木金土日])曜日?"
    r"|(?:(?P<y>[0-9]{4})年)?(?P<mo>[0-9]{1,2})月(?P<d>[0-9]{1,2})日)"
    r"(?:の?(?P<part>朝|昼|夕方|夜)(?![0-9の中食休寝ご間]))?"
)
_JA_CLOCK = _re(
    r"(?:(?P<part>午前|午後|朝|昼|夕方|夜)の?)?(?P<h>[0-9]{1,2})"
    r"(?:時(?!間)(?:(?P<half>半)|(?P<m1>[0-9]{1,2})分)?|:(?P<m2>[0-9]{2})(?![0-9:]))(?:に|から|ごろ|頃|の(?![0-9\s]))?"
)
_JA_NOON = _re(r"正午に?")
_JAPANESE = re.compile("[\u3040-\u30ff\u4e00-\u9fff]")
_JA_SEP = _re(r"[\sの的、,]*")

# Chinese, in both ways of writing it.
_ZH_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_ZH_PARTS = _table(
    ("dawn", "凌晨"), ("morning", "清晨 早上 早晨 上午 早"), ("noon", "中午"),
    ("afternoon", "下午"), ("dusk", "傍晚"), ("night", "晚上 晚间 晚間 晚"),
)
_ZH_PART = (
    r"(?:凌晨|清晨|早上(?!が)|早晨|上午|中午|下午|傍晚|晚上|晚[间間]"
    r"|[早晚](?!\s*[一两兩]\s*[点點])(?=\s*(?:$|,|(?:[0-9]{1,2}|[一二两兩三四五六七八九十]{1,3})\s*[点點时時:]))|[早晚](?=\s))"
)
_ZH_NUMBER = r"(?:[0-9]{1,4}|[零〇一二两兩三四五六七八九十]{1,3})"
_ZH_MINUTE = r"(?:[0-9]{2}|[零〇][一二三四五六七八九]|[二三四五]?十[一二三四五六七八九]?)"
_ZH_WEEK = r"(?:周|週|星期|礼拜|禮拜)"
_ZH_HOURS = r"(?:小时|小時|钟头|鐘頭)"
_ZH_DELAY = _re(
    r"(?P<in>再?[过過]\s*)?(?:(?P<half_hour>半)\s*[个個]?" + _ZH_HOURS + r"|(?=" + _ZH_NUMBER + r")"
    r"(?:(?P<years>N)\s*年\s*)?(?:(?P<months>N)\s*[个個]月\s*)?"
    r"(?:(?P<weeks>N)\s*[个個]?W\s*)?(?:(?P<days>N)\s*天\s*)?"
    r"(?:(?P<hours>N)\s*[个個]?(?P<half>半)?H(?P<half_after>半)?\s*)?(?:(?P<minutes>N)\s*分[钟鐘]?)?"
    .replace("N", _ZH_NUMBER).replace("W", _ZH_WEEK).replace("H", _ZH_HOURS)
    + r")\s*(?P<out>[之以]?[后後](?!天)(?:的(?=\S))?)?"
)
_ZH_DAY = _re(
    r"(?:(?P<near>大?[后後]天|[今明]天)|(?P<brief>[今明后後])(?P<brief_part>[早晚])上?(?![饭飯餐])"
    r"|(?P<which>下下|[下这這本])?[个個]?" + _ZH_WEEK + r"(?P<weekday>[一二三四五六日天])"
    r"(?![二三四五六日]|回(?![家来來国國去到公学學])|[\u3040-\u30ff]|\s*[到至~—–/、和或及与與跟-]\s*" + _ZH_WEEK + r"?[一二三四五六日天](?!个|個|起|些|下)"
    r"|(?:[\s,]+[一二三四五六日天](?![一-鿿]|$)))"
    r"|(?:(?P<y>[0-9]{4})\s*年\s*)?(?P<mo>" + _ZH_NUMBER + r")\s*月\s*(?P<d>" + _ZH_NUMBER + r")\s*[日号號])"
    r"(?:\s*的?(?P<part>" + _ZH_PART + r"))?"
)
_ZH_CLOCK = _re(
    r"(?:(?P<part>" + _ZH_PART + r")的?\s*)?(?P<h>[0-9]{1,2}|[零〇一二两兩三四五六七八九十]{1,3})"
    r"(?:\s*(?:[点點](?!心|名(?![额額单單])|[数數]|建[议議]|意[见見]|[\u3040-\u30ff])|时(?!间|候)|(?(part)時(?![間候に])|(?!)))[钟鐘整]?"
    r"(?:(?P<half>半)(?!\s*[个個小钟鐘天])|(?P<quarter>[一三13])刻(?![钟鐘])|\s*(?P<m1>" + _ZH_NUMBER + r")\s*分(?![钟鐘之])"
    r"|\s*(?P<m0>" + _ZH_MINUTE + r")(?=$)|(?P<m2>" + _ZH_MINUTE + r")(?=[\s,、。.!?])(?!\s+[个個人位名分块塊元号號楼樓度天]))?"
    r"|:(?P<m3>[0-9]{2})(?![0-9:]))(?:左右)?(?:的(?=\S))?"
)
# Right after an hour: minutes that were not read, or a count.
_ZH_MORE = _re(
    r"[0-9零〇]|[二三四五]?十|[一二两兩三四五六七八九](?:$|[\s,、。.!?])|\s*(?:[一二两兩三1-3]\s*刻|[过過差欠]\s*[0-9一二两兩三五十])"
)

# Words only a time in one of the four languages uses (the units and months
# English shares are left out). A text that holds one and was not read in full
# is refused instead of being read as English.
_HINT_MONTHS = _any({word: None for word in _MONTHS if word not in ("mars", "mai")})
_HINT_WORDS = r"(?<!\w)(?:" + "|".join(map(_any, (
    _DAYS, _WEEKDAYS,
    {word: None for word in _UNITS if len(word) > 3 and not word.startswith("min")},
    _table((None, "dans dentro vers minuto minutos matin soir midi minuit tarde noche "
                  "mediodía medianoche prochain próximo ans")),
))) + r")(?!\w)"
_ZH_HOUR_LIKE = (
    r"(?:(?<![0-9:.,])(?:[01]?[0-9]|2[0-4])\s*[点點](?!心|[\u3040-\u30ff])"
    r"|(?<![早晚快慢多少大小好一二两兩三四五六七八九十])[一二两兩三四五六七八九十]{1,3}[点點](?!心|[\u3040-\u30ff])"
    r"|[0-9]\s*时(?!间|候)|" + _ZH_PART + r"|夜里|夜裡|夜晚|半夜|午夜|深夜)"
)
_ZH_DAY_LIKE = (
    r"(?:[今明昨前后後]天|[今明昨后後][早晚](?![饭飯餐])|" + _ZH_WEEK + r"[一二三四五六日天末](?!回)"
    r"|每|天天|隔[天日]|工作日|平日|" + _ZH_WEEK + r"[1-7](?![0-9])|[聽听][日晚]|[后後次]日|第二天|前一天|改天|[下上这這本][个個]?(?:" + _ZH_WEEK + r"|月)|[明后後]年|天[之以]?[后後]"
    r"|(?:[0-9]|[一二三四五六七八九十])\s*[号號](?![室楼樓线線机機]))"
)
_HINT = _re(_ZH_DAY_LIKE + "|" + _ZH_HOUR_LIKE + "|" + _ZH_HOURS + r"|分[钟鐘][之以]?[后後]|" + _HINT_WORDS + r"|(?<!\w)" + _HINT_MONTHS + r"(?!\w)|(?<!\w)a\s+(?:las?\s+[0-9]|[0-9]{1,2}\s*h(?![a-z]))")
_HINT_NEXT = _re(r"[\s,]*(?:(?:du|de|del|de\s+la|por\s+la|avant|le|el|το)\s+|de\s+l')?" + _HINT_WORDS + r"(?!')")

# --- What looks like a time, read or not ---------------------------------
# A time is only trusted when the rest of the message holds nothing that could
# complete or contradict it. These patterns are wide on purpose: a refusal costs
# one more try, a reminder at the wrong hour costs the appointment.
_NUMBER = r"(?:" + _any(_COUNTS) + (
    r"|une?|una?|μια|onze|douze|treize|quatorze|seize|dix[\s-](?:sept|huit|neuf)|vingt[\s-]\w+"
    r"|once|doce|trece|catorce|dieci\w+|veinti\w+|εντεκα|δωδεκα|quarante|cinquante|cuarenta|cincuenta"
    r"|σαραντα|πενηντα)"
)
_MINUTES = (
    r"(?:cinq|dix|quinze|vingt|trente|quarante|cinquante|cinco|diez|quince|veinte|treinta|cuarenta"
    r"|cincuenta|πεντε|δεκα|δεκαπεντε|εικοσι|τριαντα|σαραντα|πενηντα)(?!\w)"
)
_SHORT_MONTH = (
    r"(?:janv?|fevr?|mar|avr|juill?|juin|aout|sept?|oct|nov|dec|ene|feb|abr|may|jun|jul|ago|aug|apr|dic"
    r"|ιαν|φεβ|μαρ|απρ|μαι|ιουν|ιουλ|αυγ|σεπτ?|οκτ|νοε|δεκ)"
)
_KANJI = r"[0-9〇一二三四五六七八九十]"
_PART_LIKE = (
    r"(?:(?<!\w)(?:mat|matin|aprem|apres[\s-]?midi|soir|nuit|midi|minuit|manana|madrugada|mediodia|tarde"
    r"|noche|medianoche|πρωι|μεσημερι|απογευμα|βραδυ|νυχτα|μεσανυχτα|morning|afternoon|evening"
    r"|night|noon|midnight)(?!\w)|朝(?![食ご])|昼(?![食ご休])|夕方|夜(?![食ご勤])|午前|午後|正午|" + _ZH_HOUR_LIKE + r")"
)
_CLOCK_LIKE = (
    r"(?:(?<![\w.,])(?:[0-9]{1,2}\s*(?:hs?(?:[0-9]{2})?|heures?|horas?|" + _AM_PM + r")(?!\w)"
    r"|(?:a\s+las?|sobre\s+las?|στις|στη|κατα\s+τις)\s+" + _NUMBER + r"(?!\w)"
    r"|(?:a\s+las?|a|vers|sobre\s+las?|στις|στη|κατα\s+τις|at)\s+[0-9]"
    r"|" + _NUMBER + r"\s+(?:heures?|horas?)(?!\w))"
    r"|(?<![0-9:])[0-9]{1,2}:[0-9]{2}(?![0-9])"
    r"|" + _KANJI + r"\s*時(?!間)|" + _PART_LIKE + r")"
)
_DAY_LIKE = (
    r"(?:(?<!\w)(?:" + _any(_DAYS) + "|" + _any(_WEEKDAYS) + r"|αποψε|ajd|aujourd\s?hui|ce\s+jour|lendemain"
    r"|(?:premier|primero)\s+(?:de\s+)?" + _any(_MONTHS)
    + r"|(?:tou(?:s|tes)\s+les|chaque|tod[oa]s\s+l[oa]s|cada|καθε|every)\s+\w+"
    r"|(?:lun|mar|mercre|jeu|vendre|same)dis|dimanches|sabados|domingos|quotidiennement|diariamente"
    r"|a\s+diario|καθημερινα"
    r"|(?:avant[\s-])?hier|ayer|anoche|anteayer|ε?χθεσ|today|tomorrow|tonight|yesterday"
    r"|(?:mon|tues|wednes|thurs|fri|satur|sun)day|week[\s-]?end|επομενη|μεθεπομενη"
    r"|(?:semaine|semana|mois|mes|week|month)\s+(?:prochaine?|proxim[ao]|que\s+viene|qui\s+vient)"
    r"|(?:proxim[ao]|next|cette|esta|this)\s+(?:semaine|semana|mes|week|month)"
    r"|[0-9]{1,2}(?:er)?\s*(?:de\s+|του\s+)?(?:" + _any(_MONTHS) + "|" + _SHORT_MONTH + r"\.?)"
    r"|(?:lun|mar|mer|jeu|ven|sam|dim|mie|jue|vie|sab|dom)\.?\s+[0-9]{1,2}"
    r"|[0-9]{1,2}/[0-9]{1,2}(?:/[0-9]{2,4})?|[0-9]{1,2}[.-][0-9]{1,2}[.-][0-9]{2,4}"
    r"|(?:le|el|dia|στις|την|the)\s+[0-9]{1,2}"
    r"|(?:dans|en|dentro\s+de|σε|in)\s+(?:[0-9]+|" + _NUMBER + r")\s+(?:" + _any(_UNITS)
    + r"|days?|weeks?|months?|hours?))(?!\w)"
    r"|" + _KANJI + r"\s*日(?!本)|[0-9]\s*月|曜|[今明昨]日|今[夜晩朝]|明後日|あした|あさって"
    r"|毎[日週月年朝晩]|[先今来]週|[来今]月|来年|[月週]末|日後|週間後|" + _ZH_DAY_LIKE + "|" + _PART_LIKE + r")"
)
_ANY_DAY, _ANY_CLOCK, _ZH_ANY_DAY = _re(_DAY_LIKE), _re(_CLOCK_LIKE), _re(_ZH_DAY_LIKE)
# Asked of a message whose time names no day: whatever may be its day.
_SOME_DAY = _re(
    r"(?<!\w)(?:" + _any(_MONTHS) + r"|(?:le|el)\s+" + _NUMBER + r"|week|month|we|finde|σαββατοκυριακο"
    r"|jours|semaines?|mois|annees?|dias|otro\s+dia|semanas?|meses|(?:del?|el|un|este|otro)\s+mes|anos?"
    r"|μερεσ|εβδομαδ\w+|μηνα|μηνεσ|χρονο|dmn|dem|dm1|2main|mnn|pasado|αντιμεθαυριο"
    r"|(?:lun|mar|mer|jeu|ven|sam|dim|mie|jue|vie|sab|dom|δευτ|τριτ|τετ|πεμ|παρ|σαβ)\.(?=\s)"
    r"|(?:lun|mar|ven|sam|dim|mie|jue|vie|sab|δευτ|τριτ|τετ|πεμ|παρ|σαβ)(?=\s+(?:[0-9]|a\s|στις))"
    r"|dia\s+(?:de|siguiente|" + _NUMBER + r")|al\s+dia|par\s+jour|jour\s+(?:de\s+l'an|ferie)|veille|hebdo"
    r"|diario|l'an|rentree|printemps|automne|hiver|primavera|verano|otono|invierno|w-e|vier"
    r"|(?:ιανουαρι|φεβρουαρι|μαρτι|απριλι|μαι|ιουνι|ιουλι|αυγουστ|σεπτεμβρι|οκτωβρι|νοεμβρι|δεκεμβρι)ο[σν]?"
    r"|δευτερεσ|παραμεθαυριο|του\s+χρονου|σκ"
    r"|noel|reveillon|paques|saint[\s-]sylvestre|nouvel\s+an|navidad|nochebuena|nochevieja|pascua"
    r"|χριστουγεννα|παραμονη|πρωτοχρονια|πασχα|christmas|easter)(?!\w)"
    r"|明[々明]後日|翌|あす(?!か)|(?<!\w)[月火水木金土日]\s?[0-9]|[(（][月火水木金土日][)）]"
    r"|クリスマス|大晦日|元[日旦]|正月"
    r"|除夕|春[节節]|圣诞|聖誕|平安夜|中秋|端午|国庆|國慶|[年月]底|月初|初[一二三四五六七八九十]"
    r"|元旦|五一|十一(?![月点點时個个])|双十[一二]|雙十[一二]"
)
_ZH_SOLAR = r"(?<![0-9.-])(?:[0-9]{4}[.-])?(?:0?[1-9]|1[0-2])[.-](?:0?[1-9]|[12][0-9]|3[01])(?=\s|$)"
_ZH_REST = _re(_ZH_DAY_LIKE + "|" + _ZH_HOUR_LIKE + r"|除夕|春[节節]|圣诞|聖誕|平安夜|中秋|端午|国庆|國慶|[年月]底|月初|初[一二三四五六七八九十]|元旦|双十|五一")
_ZH_DATE = _re(_ZH_SOLAR + r"|[0-9]{1,2}/[0-9]{1,2}(?![0-9/])|(?<!\w)[一二三四五六日]{2,}(?!\w)")
_HAN = re.compile("[\u4e00-\u9fff]")
_TWO_DATES = _re(r"[0-9]/[0-9]{1,2}(?![0-9/]).{0,200}?(?<![0-9/])[0-9]{1,2}/[0-9]|[0-9]:[0-9]{2}.{0,200}?[0-9]:[0-9]{2}")
_CUT = _re(r"\s*(?:[(（]\s*[一二三四五六日天周週星禮礼]|[之以]?前|[~〜—–、-]\s*[0-9])")
_KANA = re.compile("[\u3040-\u30ff]")
_ZH_ONLY = _re(r"[今明后後]天|[周点點们這这个個每晚]|[上中下]午|凌晨|星期|[礼禮]拜")
_ZH_JA = _re(r"[今明后後]天|[这這个個们每晚周]|[上中下]午|凌晨|星期|[礼禮]拜")
_SMALL = (
    r"(?:(?:l[ea]s?|el|los|d[ue]|del|des|au|a|al|en|dans|por|ce|cette|esta|este|το|του|τησ|την|τη|στις"
    r"|στη|μετα|vers|avant|apres|antes|despues|entre|pour|para|για|the|on|at|in|next|qui|que)\s+|de\s+l')"
)
# The rest of a time, cut off right after what was read.
_CONTINUES = _re(
    r"の|\s*[之以]前|\s*[之以]?[内內]|[\s,、]*(?:和|跟|[与與及]|或者?|[还還]是|[到至]|[—–]+)\s*(?:[0-9]{1,2}\s*[点點:]|" + _DAY_LIKE + "|" + _CLOCK_LIKE + r")|、\s*" + _ZH_HOUR_LIKE + r"|\s*[到至]\s*(?:[0-9]|" + _ZH_NUMBER + r"\s*[点點月]|" + _ZH_DAY_LIKE + "|" + _ZH_PART + r")"
    r"|\s*(?:分?前|[〜~])|[.,:/-][0-9]|\s*(?:[0-9]{2}(?!\w)|[0-9]+\s?m(?!\w)|[½¼¾⅓⅔])|\s*[(（]\s*[0-9月火水木金土日]|[\s、]*半"
    r"|[\s、]*(?:" + _KANJI + r"+[分時日])"
    r"|[\s,]*(?:et|y|και|moins|menos|παρα|and|ou|o|or|-|jusqu'a|hasta|μεχρι|εως|to|until)\s+"
    r"(?:[0-9]|" + _MINUTES + r"|demie?|quart|media|cuarto|μιση?|τεταρτο)"
    r"|[\s,]*(?:(?:moins|menos|παρα)(?!\w)|en\s+(?:huit|quinze|ocho|quince)(?!\w)|" + _MINUTES + r"|" + _SHORT_MONTH + r"\.?(?!\w)"
    r"|(?:et|y|και|ou|o|and|or)?\s*" + _SMALL + r"{0,3}(?:semaine|semana|mois|εβδομαδα|μηνα)(?!\w)"
    r"|(?:(?:et|y|και|ou|o|and|or|-)\s+)?" + _SMALL + r"{0,3}(?:" + _DAY_LIKE + "|" + _CLOCK_LIKE + r"))"
)
# After "18時に" only another time is one: "明日18時に夜ご飯".
_CONTINUES_JA = _re(r"[\s、]*(?:" + _KANJI + r"+[時日]|.?曜)")
# "demain EN SOIRÉE", "mañana TEMPRANO": a day with an hour of its own.
_LOOSE = _re(
    r"\s*(?:[早晚](?![点點上])|一早|一大早|大?清早|大早|午[后後间間]|黄昏|黃昏"
    r"|(?:[早午晚]?[饭飯餐]|睡|[上下]班|放[学學]|[上下][课課])[以之]?[前后後]|[以之][后後])"
    r"|\s*[0-9]{1,2}(?:\s*[ap]\.?m|\s?h|[.:][0-9]{2}|,\s*[0-9]{1,2}\s*[点點])|\s*[0-9]{4}(?![0-9年])|(?<=[午上晚晨])\s*[0-9]|"
    r"\s+[0-9]|[\s,]*(?:" + _any(_COUNTS) + r"(?!\w)|a\s+l'aube|al\s+(?:amanecer|anochecer)"
    r"|(?:a|de)\s+la\s+premiere|(?:a\s+eso|hacia|desde|tipo|sobre|cerca)(?!\w)"
    r"|(?:το\s+)?(?:ξημερωμα|χαραμα|βραδακι|μεσημερακι|απογευματακι)(?:τα)?(?!\w)"
    r"|(?:(?:(?:dans|en|a|fin|debut|de|la|το)\s+){1,3}(?:matinee|soiree|journee|primera|ultima"
    r"|tardecita|βραδακι)|tot|tard|temprano|νωρις|αργα|avant|apres|entre|antes|despues|πριν|μετα"
    r"|before|after|between|early|late)(?!\w))"
)
# "the meeting OF tomorrow at 6pm", "BEFORE 6pm": not when to remind.
_GOVERNS = _re(
    r"(?<!\w)(?:d[ue]|del|des|d'|avant|apres|depuis|entre|jusqu'a|jusque|sauf|pas|ni|ou|et|pour|par"
    r"|antes(?:\s+de)?|despues(?:\s+de)?|desde|hasta|para|sin|no|o|y|πριν|μετα|μεχρι|απο|για|και|η|του|τησ"
    r"|before|after|until|by|for|from|of|and|or|not"
    r"|chaque|les|los|las|cada|tou(?:s|tes)|tod[oa]s|καθε|every|each|の|まで|前|毎週)\s*,?$|[0-9]\s*[/-]\s*$"
    r"|(?:每|[到至从從和或零]|[農农阴陰旧舊][历曆]|[0-9一二两兩三四五六七八九十]\s*[、,~])\s*$"
)


# ---------------------------------------------------------------------------
# Reading one expression at one position
# ---------------------------------------------------------------------------


class _Clock(NamedTuple):
    hour: int  # 24 is the midnight that ends the day
    minute: int
    end: int
    marked: bool  # "à 18h", "a las 18:00", "18時": a clock time by itself
    local: bool  # written in a way English does not use
    short: bool  # "18h", which is also the short form of a delay
    # "a las 3": said on a 12-hour clock without its half of the day.
    vague: bool = False


class _Day(NamedTuple):
    date: datetime.date
    end: int
    part: Optional[str]
    rolls: bool  # no year was given: a past one means the next one
    needs_clock: bool


# Part of the day -> (first, last) hour as said on a 12-hour clock, then on 24.
_SAID = {
    "am": ((1, 11), (0, 11)),
    "pm": ((1, 11), (12, 23)),
    "dawn": ((1, 6), (0, 6)),
    "morning": ((1, 11), (0, 11)),
    "noon": ((1, 4), (11, 16)),
    "afternoon": ((1, 8), (12, 20)),
    "dusk": ((4, 7), (16, 19)),
    "night": ((5, 11), (17, 24)),
}


def _hour(hour, part):
    """``hour`` on the 24-hour clock, given the part of the day it was said with."""
    if part is None:
        if hour > 24:
            raise Unsure
        return hour
    if hour == 12 and part in ("am", "dawn", "night"):
        return 24 if part == "night" else 0
    (low, high), (first, last) = _SAID[part]
    if first <= hour <= last:
        return hour
    if low <= hour <= high and part not in ("am", "dawn", "morning"):
        return hour + 12
    raise Unsure


def _unlike_chinese(plain):
    """In a Japanese text, "10点" is a score and "3号車" a coach."""
    if _KANA.search(plain) and not _ZH_JA.search(plain):
        return plain.replace("点", "_").replace("号", "_")
    return plain


def _is_vague(digits):
    return digits[0] != "0" and 1 <= int(digits) <= 11


def _zh_number(text):
    """12 for "12", "十二"; a LookupError for what is no number."""
    if text.isascii():
        return int(text)
    tens, ten, ones = text.partition("十")
    if ten:
        return 10 * (_ZH_DIGITS[tens] if tens else 1) + (_ZH_DIGITS[ones] if ones else 0)
    return _ZH_DIGITS[text[1:] if len(text) == 2 and text[0] in "零〇" else text]


def _read_zh_clock(text, pos, part):
    match = _ZH_CLOCK.match(text, pos)
    if not match or (match["m3"] and not match["part"]):
        return None  # "18:30": read with the Japanese ones
    if match["m3"] is None and _ZH_MORE.match(text, match.end()):
        raise Unsure  # "6点10个人": ten past six, or ten people?
    if match["part"] == "凌晨" and part not in (None, "dawn"):
        raise Unsure  # "明晚凌晨1点": the night before that day, or after?
    if match["half"]:
        minute = 30
    elif match["quarter"]:
        minute = 15 if match["quarter"] in "一1" else 45
    else:
        minute = _zh_number(match["m1"] or match["m0"] or match["m2"] or match["m3"] or "0")
    said = _ZH_PARTS.get(match["part"], part)
    hour = _zh_number(match["h"])
    # 12 too: "12点睡觉" said in the evening is midnight.
    vague = said is None and match["h"][0] != "0" and 1 <= hour <= 12
    return _clock(_hour(hour, said), minute, match.end(), True, True, False, vague)


def _read_clock(text, pos, part=None, after_day=False):
    for pattern, hour in ((_NOON, 12), (_MIDNIGHT, 24), (_JA_NOON, 12)):
        match = pattern.match(text, pos)
        if match:
            return _Clock(hour, 0, match.end(), True, True, False)
    clock = _read_zh_clock(text, pos, part)
    if clock:
        return clock
    match = _JA_CLOCK.match(text, pos)
    if match and (
        "時" in match[0] or match["part"]
        # "明日13:00会議", "18:30に会議": 13:00 alone may be English.
        or _JAPANESE.search(text[max(0, pos - 1) if after_day else pos:match.end() + 1])
    ):
        minute = 30 if match["half"] else int(match["m1"] or match["m2"] or 0)
        said = _PARTS.get(match["part"], part)
        hour = _hour(int(match["h"]), said)
        vague = said is None and _is_vague(match["h"])
        return _clock(hour, minute, match.end(), True, True, False, vague)
    match = _CLOCK.match(text, pos)
    if not match:
        return None
    spoken = _value(_PARTS, match["part"]) if match["part"] else None
    half = _PARTS[re.sub(r"[\s.]", "", match["ap"])] if match["ap"] else None
    said = half or spoken
    minutes = match["m1"] or match["m2"] or match["m3"]
    if match["m3"]:
        if not match["mark"] and not after_day:
            return None
        if (match["mark"] or "").startswith("στισ") and not after_day and int(minutes) <= 12:
            raise Unsure  # "στις 5.10": ten past five, or 5 October?
    if match["word"] is None and minutes is None:
        # A bare number is an hour in "a las 6", "à 6 pm", and "demain à 18"
        # when nothing follows; "à 5 km" is not a time.
        alone = after_day and match["mark"] and not text[match.end():].strip()
        if not (match["free"] or said or alone):
            return None
    marked = bool(match["mark"] or match["hh"] or spoken or (half and not match["ap"].isascii()))
    return _clock(
        _hour(int(match["h"]), said or part), int(minutes or 0), match.end(),
        marked, bool(marked or match["word"]),
        bool(match["word"] and not minutes and not marked),
        bool(match["free"] and not (said or part) and _is_vague(match["h"])),
    )


def _clock(hour, minute, *rest):
    if minute > 59 or (hour == 24 and minute):
        raise Unsure
    return _Clock(hour, minute, *rest)


def _date(year, month, day):
    try:
        return datetime.date(year, month, day)
    except ValueError:
        raise Unsure from None


def _read_ja_day(text, pos, today):
    match = _JA_DAY.match(text, pos)
    if not match:
        return None
    part = _PARTS.get(match["part"])
    if match["mo"]:
        date = _date(int(match["y"] or today.year), int(match["mo"]), int(match["d"]))
        return _Day(date, match.end(), part, not match["y"], False)
    if match["week"]:
        index = "月火水木金土日".index(match["week"])
        ahead = 7 - today.weekday() + index if match["next"] else (index - today.weekday() - 1) % 7 + 1
    else:
        ahead = 2 if match["two"] else 1 if match["one"] else 0
        if match["night"]:
            part = "night"
    return _Day(today + datetime.timedelta(days=ahead), match.end(), part, False, False)


def _read_zh_day(text, pos, today):
    match = _ZH_DAY.match(text, pos)
    if not match:
        return None
    part = _ZH_PARTS.get(match["part"] or match["brief_part"])
    if match["brief_part"] and part != _ZH_PARTS[match["brief_part"]]:
        raise Unsure  # "明晚凌晨1点"
    if match["mo"]:
        date = _date(int(match["y"] or today.year), _zh_number(match["mo"]), _zh_number(match["d"]))
        return _Day(date, match.end(), part, not match["y"], False)
    if match["weekday"]:
        ahead = "一二三四五六日".index(match["weekday"].replace("天", "日")) - today.weekday()
        if match["which"] in ("下", "下下"):
            ahead += 7 * len(match["which"])
        elif match["which"] is None:
            if not ahead:
                raise Unsure  # "周五", said on a Friday: today, or in 7 days?
            ahead %= 7
        elif ahead < 0:
            raise Unsure  # "this Monday", said on a Friday
    else:
        near = match["near"] or match["brief"]
        ahead = 3 if near[0] == "大" else {"今": 0, "明": 1}.get(near[0], 2)
    return _Day(today + datetime.timedelta(days=ahead), match.end(), part, False, False)


def _read_day(text, pos, now):
    today = now.date()
    # "1月5日" is both; the longer one also read the part of the day.
    days = [day for day in (_read_ja_day(text, pos, today), _read_zh_day(text, pos, today)) if day]
    if days:
        return max(days, key=lambda day: day.end)
    match = _THIS.match(text, pos)
    if match:
        part = "night" if match["now"] else _value(_PARTS, match["part"])
        return _Day(today, match.end(), part, False, False)
    match = _NAMED_DAY.match(text, pos)
    if match:
        part = _value(_PARTS, match["part"]) if match["part"] else None
        ahead = datetime.timedelta(days=_value(_DAYS, match["day"]))
        return _Day(today + ahead, match.end(), part, False, False)
    match = _WEEKDAY.match(text, pos)
    if match:
        index = _WEEKDAYS[match["day"]]
        dated = _DATE.match(text, _SEP.match(text, match.end()).end())
        if dated:  # "lundi 5 janvier": the date decides, and must agree
            day = _dated(dated, today)
            if day.date.weekday() != index:
                raise Unsure
            return day
        part = _value(_PARTS, match["part"]) if match["part"] else None
        ahead = datetime.timedelta(days=(index - today.weekday() - 1) % 7 + 1)
        if ahead.days <= 2 and _NEXT.search(match[0]):
            raise Unsure  # "mardi prochain" on a Monday: tomorrow, or in 8 days?
        return _Day(today + ahead, match.end(), part, False, False)
    match = _DATE.match(text, pos)
    if match:
        return _dated(match, today)
    match = _NUMERIC_DATE.match(text, pos)
    if match:
        return _read_numeric_date(text, match, today)
    match = _MONTH_DAY.match(text, pos)
    if match:
        wanted = int(match["d"])
        clock = _read_clock(text, _SEP.match(text, match.end()).end(), after_day=True)
        later = clock and (clock.hour, clock.minute) > (now.hour, now.minute)
        for ahead in range(0 if later else 1, 63):
            date = today + datetime.timedelta(days=ahead)
            if date.day == wanted:
                return _Day(date, match.end(), None, False, True)
        raise Unsure
    return None


def _dated(match, today):
    month = _MONTHS[match["month"]]
    day, year = int(match["d"]), int(match["y"] or today.year)
    if not match["y"] and (month, day) < (today.month, today.day):
        year += 1
    return _Day(_date(year, month, day), match.end(), None, not match["y"], False)


def _read_numeric_date(text, match, today):
    """``31/12`` is day first in Europe but month first in English and Japanese:
    it is read here only when something says which one it is."""
    day, month = int(match["d"]), int(match["mo"])
    if _JAPANESE.search(text) and not match["art"]:
        day, month = month, day
    clock = _read_clock(text, _SEP.match(text, match.end()).end(), after_day=True)
    said = match["art"] or (clock and clock.local) or (day > 12 and (clock or match["y"]))
    if not said:
        return None
    year = int(match["y"] or today.year)
    if year < 100:
        year += 2000
    if not match["y"] and (month, day) < (today.month, today.day):
        year += 1
    return _Day(_date(year, month, day), match.end(), None, not match["y"], False)


_FRENCH_UNITS = {"heure", "heures", "minutes", "jour", "jours", "semaine", "semaines", "mois"}
_ENGLISH_UNITS = {"h", "min", "mins", "minute", "minutes"}


def _read_zh_delay(text, pos):
    match = _ZH_DELAY.match(text, pos)
    if not match or not (match["in"] or match["out"]):
        return None
    units = ("years", "months", "weeks", "days", "hours", "minutes")
    if not match["out"] and any(match[u] in ("两", "兩") for u in units[:4]):
        raise Unsure  # "过两天": in a few days
    values = {unit: _zh_number(match[unit]) for unit in units if match[unit]}
    if match["half_hour"] or match["half"] or match["half_after"]:
        values["minutes"] = values.get("minutes", 0) + 30
    return (values, match.end()) if values else None


def _read_delay(text, pos, strict):
    """``({unit: count}, end)`` for "dans 3 jours", or None.

    Without its "dans" a delay needs a figure, and ``strict`` (the end of a
    message, where "attendre 3 jours" is no delay) refuses it.
    """
    match = _JA_DELAY.match(text, pos)
    if match:
        values = {k: int(v) for k, v in match.groupdict().items() if v and k != "half"}
        if match["half"]:
            values["minutes"] = values.get("minutes", 0) + 30
        return values, match.end()
    delay = _read_zh_delay(text, pos)
    if delay:
        return delay
    start = _DURATION_IN.match(text, pos)
    if strict and not start:
        return None
    at = start.end() if start else pos
    match = _HALF_HOUR.match(text, at)
    if match:
        if not start:
            return None
        return {"minutes": 30 if match["half"] else 15}, match.end()
    total, end, said = collections.Counter(), None, set()
    while True:
        match = _ITEM.match(text, at)
        if not match:
            break
        if not start and not match["n"].isdigit():
            break
        count = int(match["n"]) if match["n"].isdigit() else _COUNTS.get(match["n"], 1)
        if match["m"]:
            if not start and end is None and not match[0].endswith("n"):
                raise Unsure  # "18h30": a time or a delay?
            total.update(hours=count, minutes=int(match["m"]))
            unit = None
            said.add("h30")
        else:
            if match["unit"] in ("an", "mes") and count != 1:
                break
            said.add(match["unit"])
            unit = _UNITS[match["unit"]]
            total[unit] += count
        end = match.end()
        half = _AND_HALF.match(text, end)
        if half:
            if unit not in ("hours", "days"):
                raise Unsure
            total.update({"minutes": 30} if unit == "hours" else {"hours": 12})
            end = half.end()
        at = _AND.match(text, end).end()
    if end is None:
        return None
    if start and start[0].startswith("en") and said & _FRENCH_UNITS:
        raise Unsure  # "apprendre le piano en 3 semaines": how long, not when
    if not start:
        if said <= _ENGLISH_UNITS:
            return None  # "10 min", "2 h": tools/time.py reads those
        if set(total) == {"hours"} and 5 < total["hours"] < 24:
            raise Unsure  # "20 heures": in 20 hours, or at 20:00?
    return total, end


def _at(date, clock, zone):
    if clock.hour == 24:
        date, clock = date + datetime.timedelta(days=1), clock._replace(hour=0)
    return datetime.datetime(date.year, date.month, date.day, clock.hour, clock.minute, tzinfo=zone)


def _later(now, delay):
    """``now`` plus ``delay``: days keep the time on the clock, hours are real ones."""
    days = {k: n for k, n in delay.items() if k not in _REAL}
    if days:  # adding nothing would still lose which of two equal hours this is
        now += relativedelta(**days)
    rest = datetime.timedelta(**{k: n for k, n in delay.items() if k in _REAL})
    return (now.astimezone(UTC) + rest).astimezone(now.tzinfo)


_EN_ITEM = r"(?:[0-9]{1,6}|an?)\s*(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)"
_EN_DELAY = _re(r"(?:in\s+)?" + _EN_ITEM + r"(?:\s*(?:,|and\s)?\s*" + _EN_ITEM + r")*")
_EN_PART = _re(r"(?P<n>[0-9]+|an?)\s*(?P<unit>[hms])")


def english_delay(text, now):
    """``now`` plus "in 2 hours" / "90 minutes" in real time, or None for
    anything else. parsedatetime adds them on the wall clock, which is wrong by
    an hour when the clocks change in between."""
    plain = _plain(text.strip())
    if not _EN_DELAY.fullmatch(plain):
        return None
    units = {"h": "hours", "m": "minutes", "s": "seconds"}
    delay = collections.Counter()
    for part in _EN_PART.finditer(plain):
        delay[units[part["unit"]]] += int(part["n"]) if part["n"].isdigit() else 1
    return _later(now, delay)


_EN_UNITS = {
    "w": "weeks", "d": "days", "h": "hours", "m": "minutes", "s": "seconds",
}
# "1h 30m", "1 day and 2 hours": two parts or more, each smaller than the one before.
# Not "1h 30 minutes of yoga": the second part is the message.
_EN_LONG_ITEM = (
    r"[0-9]{1,5}\s*(?:weeks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)"
    r"(?![a-z]|\s*(?:of|de)\s|\s+d['\u2019])"
)
_EN_LONG = _re(
    _EN_LONG_ITEM + r"(?:\s*(?:,\s*)?(?:and\s+)?" + _EN_LONG_ITEM + r")++"
    # "30m\u00b2 garage"; "at 6pm" and "from now" belong to the time: read elsewhere.
    r"(?![0-9\u00b2/-]|\s+(?:at\s+(?:[0-9]|noon|midnight)|from\s+now|ago\b))"
)
_EN_LONG_PART = _re(
    r"(?P<n>[0-9]+)\s*(?P<unit>[wdhms])(?P<single>(?:eek|ay|our|inute|econd)(?![a-z]))?"
)
# From here a later part is the message: "2h 100m dash".
_EN_LONG_CAP = {"d": 7, "h": 24, "m": 60, "s": 60}


def english_delay_start(text, now):
    """``(moment, end)`` for a delay in several parts at the start of ``text``.

    None for a single part, or when the parts do not read as one delay ("1h 5 minute
    break"): then only the first one is the delay, as before.
    """
    match = _EN_LONG.match(_plain(text))
    if match is None:
        return None
    found = list(_EN_LONG_PART.finditer(match[0]))
    parts = [(p["unit"], int(p["n"])) for p in found]
    order = ["wdhms".index(unit) for unit, _n in parts]
    if order != sorted(set(order)):
        return None
    if any(p["single"] and int(p["n"]) > 1 for p in found):
        return None
    if any(n >= _EN_LONG_CAP[unit] for unit, n in parts[1:]):
        return None
    return _later(now, {_EN_UNITS[unit]: n for unit, n in parts}), match.end()


def _read_day_and_clock(text, pos, now):
    """``(dt, end, kind, zoned)`` for a day, a time, or both in either order."""
    today = now.date()
    day = _read_day(text, pos, now)
    if day:
        clock = _read_clock(text, _after(text, day.end), day.part, after_day=True)
    else:
        clock = _read_clock(text, pos)
        if clock is None:
            return None
        day = _read_day(text, _SEP.match(text, clock.end).end(), now)
        if day and clock.short:
            raise Unsure  # "18h demain": 18:00, or in 18 hours?
        if day and day.needs_clock:
            raise Unsure
        if day is None:
            if not clock.marked:
                return None
            if clock.vague and clock.hour < 7:
                raise Unsure  # "a las 3" is rarely the night
            dt = _at(today, clock, now.tzinfo)
            if dt.astimezone(UTC) <= now.astimezone(UTC):
                if clock.vague and now.hour < clock.hour + 12:
                    raise Unsure  # "a las 9" said at noon: tonight, or tomorrow?
                dt = _at(today + datetime.timedelta(days=1), clock, now.tzinfo)
            return dt, clock.end, CLOCK, True
        if day.part and clock.hour < 24:
            clock = clock._replace(hour=_hour(clock.hour, day.part), vague=False)
        clock = clock._replace(end=day.end)
    if clock is None:
        if day.needs_clock:
            return None
        if day.part:
            clock = _Clock(_PART_HOURS[day.part], 0, day.end, True, True, False)
            return _on(day, clock, now), day.end, DAY, True
        # Like "tomorrow" in English: the same time, on that day.
        same = _Clock(now.hour, now.minute, day.end, True, True, False)
        return _on(day, same, now).replace(second=now.second), day.end, DAY, False
    if clock.vague and clock.hour < 7:
        raise Unsure
    return _on(day, clock, now), clock.end, FULL, True


def _after(text, pos):
    return max(_SEP.match(text, pos).end(), _JA_SEP.match(text, pos).end())


def _on(day, clock, now):
    if clock.hour == 24 and day.date != now.date():
        raise Unsure  # "demain à minuit": the one before the day, or after?
    dt = _at(day.date, clock, now.tzinfo)
    if day.rolls and dt.astimezone(UTC) <= now.astimezone(UTC):
        date = day.date
        dt = _at(_date(date.year + 1, date.month, date.day), clock, now.tzinfo)
    return dt


def _read_at(text, pos, now, strict=False):
    """The time written at ``pos``, or None; raises :class:`Unsure`."""
    try:
        found = _read_expression(text, pos, now, strict)
        # Nobody plans that far, and the last years cannot change zone.
        if found and abs(found.dt.year - now.year) > 100:
            raise Unsure
        return found
    except (LookupError, OverflowError, ValueError) as error:
        raise Unsure from error


def _read_expression(text, pos, now, strict):
    read = _read_day_and_clock(text, pos, now)
    if read:
        dt, end, kind, zoned = read
        return Found(dt, pos, end, zoned, kind)
    read = _read_delay(text, pos, strict)
    if read is None:
        return None
    delay, end = read
    later = _later(now, delay)
    if not _REAL.isdisjoint(delay):
        return Found(later, pos, end, False, FULL)
    clock = _read_clock(text, _after(text, end), after_day=True)
    if clock is None:
        return Found(later, pos, end, False, DAY)
    if clock.hour == 24 or (clock.vague and clock.hour < 7):
        raise Unsure
    return Found(_at(later.date(), clock, now.tzinfo), pos, clock.end, True, FULL)


# ---------------------------------------------------------------------------
# The three ways a time is given
# ---------------------------------------------------------------------------


# "a 6 pm call", "take a 7:30 bus", "a 2h nap": English, not "à 18h" or "a 18h30".
_A_THING = re.compile(r"[aA] (?!(?:1[3-9]|2[0-4])\s?h|[0-9]{1,2}\s?h[0-9]{2})[0-9]")


def read_start(text, now):
    """The time a message starts with, or None. ``text`` must be NFC."""
    plain = _unlike_chinese(_plain(text))
    found = _read_at(plain, 0, now)
    if found is None:
        return None
    japanese = plain[found.end - 1] in "にらろ頃の的"
    if (_CONTINUES_JA if japanese else _CONTINUES).match(plain, found.end):
        raise Unsure
    if found.kind != FULL and _ANY_DAY.search(plain, found.end):
        raise Unsure
    if found.kind == DAY and (
        _ANY_CLOCK.search(plain, found.end) or _LOOSE.match(plain, found.end)
    ):
        raise Unsure
    if found.kind == CLOCK and (
        _SOME_DAY.search(plain, found.end) or _A_THING.match(text)
        or (_ZH_ONLY.search(plain) and _ZH_DATE.search(plain, found.end))
    ):
        raise Unsure
    return found


def read_end(text, now):
    """The time a message ends with, or None. ``text`` must be NFC.

    The first position that reads up to the end wins, so "demain à 18h" is
    found before its own "à 18h".
    """
    text = text.rstrip(" .!?。！？")
    plain = _unlike_chinese(_plain(text))
    for word in re.finditer(r"(?:(?<!\S)|(?<=[，。；]))\S", text[-_TAIL:]):
        pos = max(0, len(plain) - _TAIL) + word.start()
        found = _read_at(plain, pos, now, strict=True)
        if found and found.end == len(plain):
            before = plain[:pos]
            if found.kind == CLOCK and (
                _SOME_DAY.search(plain) or _A_THING.match(text, pos)
                or (_ZH_ONLY.search(plain) and _ZH_DATE.search(before))
            ):
                raise Unsure
            if _ANY_DAY.search(before) or _GOVERNS.search(before) or (
                found.kind != FULL and _ANY_CLOCK.search(before)
            ):
                raise Unsure
            return found
    if _ZH_ANY_DAY.search(plain):
        raise Unsure  # "吃药 每天 18:00": the hour alone would be read as English
    return None


_ENGLISH = re.compile(
    r"(?<!\w)(?:tomorrow|today|tonight|(?:mon|tues|wednes|thurs|fri|satur|sun)day|next|in|at|on|noon"
    r"|midnight|morning|afternoon|evening|night|(?:hour|day|week|month|year)s?|[0-9:]+\s*[ap]m"
    r"|[0-9]+\s*(?:m|mins?|minutes?|s|secs?|seconds?|hrs?)|[a-z]+\s+(?:mins?|minutes?|seconds?)"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+[0-9]+(?:st|nd|rd|th)?"
    r"|[0-9]+(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
    r"|[0-9]{4}-[0-9]+-[0-9]+|[0-9]+/[0-9]+(?:/[0-9]+)?|[0-9]{1,2}:[0-9]{2})(?!\w)"
)
# English for Monday, March... but "my" in French, "sun" for nobody else.
_FALSE_FRIEND = re.compile(r"(?:mon|mar|mer|sun|sat|dim|dom)(?!\w)")
_BARE_HOUR = _re(r"[\s.,]*(?:(?:a|vers|a\s+las?|στις)\s+)?(?:[0-9]{1,2}h(?:[0-9]{2})?(?!\w)|[0-9]{1,2}時(?!間))")
_DATED_HOUR = re.compile(r"[0-9]\s+[0-9]{1,2}h(?!\w)")
_A_HOUR = re.compile(r"(?<!\w)[àÀ]\s*[0-9]")
_SLASHED = re.compile(r"(?<![0-9/])([0-9]{1,2})/([0-9]{1,2})(?![0-9])")
_ONLY_HOUR = re.compile(r"(?:(?<=\s)|^)([0-9]{1,2})h(?=\s|$)", re.IGNORECASE)


def is_false_friend(text):
    """Whether a text starts with "mon" or "mar", which are days in English only."""
    return _FALSE_FRIEND.match(_plain(text)) is not None


def is_unsure_outside_english(text, month_first=False):
    """Whether this means one thing in English and another elsewhere: 5/1 is
    the 1st of May or the 5th of January, "20h" is a delay or a time.

    For a text nothing else could read, from a member who does not use the bot
    in English. A delay of 13 to 23 hours is rare, those hours are not.
    """
    date = _SLASHED.search(text)
    if date and not month_first and int(date[1]) != int(date[2]) and max(int(date[1]), int(date[2])) < 13:
        return True
    text = text.strip()
    hour = _ONLY_HOUR.search(text)
    if not hour or (hour.start() and hour.end() != len(text)):
        return False
    return 13 <= int(hour[1]) <= 23 or (hour.start() > 0 and 6 <= int(hour[1]) <= 23)


def is_english(text, begin, end, english_member=True):
    """Whether ``text[begin:end]``, which parsedatetime took for a time, is one.

    It takes "mon" for a Monday in "mon dentiste demain à 18h". Only asked of a
    text holding a time word of the other languages, or from a member who does
    not use the bot in English.
    """
    plain = _plain(text)
    if _BARE_HOUR.match(plain, end):
        return False  # "5 nov. 9h dentiste"
    rest = plain[:begin] + " " + plain[end:]
    if _ZH_REST.search(rest) or (
        _HAN.search(plain) and (_TWO_DATES.search(plain) or _CUT.match(plain, end))
    ):
        return False  # "18:00 开会 明天", "tomorrow 下午3点 开会"
    if not english_member and (
        _FALSE_FRIEND.match(plain, begin) or _DATED_HOUR.search(plain, begin, end)
    ):
        return False
    if english_member and not (_HINT.search(plain) or _A_HOUR.search(text)):
        return True
    return bool(
        _ENGLISH.search(plain, begin, end) and not _HINT_NEXT.match(plain, end)
    )


def read_all(text, now):
    """The time a whole field holds, or None when it is not in these languages."""
    text = unicodedata.normalize("NFC", text).strip()
    plain = _plain(text)
    found = read_start(text, now)
    if found and not plain[found.end:].strip(" .!?。"):
        return found
    if found or _HINT.search(plain) or _A_HOUR.search(text) or any(c.isalpha() and ord(c) > 0x24F for c in plain):
        raise Unsure
    return None
