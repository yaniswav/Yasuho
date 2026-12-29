"""tools/time_words.py: times written in French, Spanish, Greek and Japanese.

Everything is read against one fixed instant, Friday 2026-12-25 12:00 in Paris,
which is not UTC: a clock time read in the wrong zone fails here.
"""

import asyncio
import contextlib
import datetime
import re
import time
import types
from zoneinfo import ZoneInfo

import pytest
from discord.ext import commands

from tools import i18n, time_words
from tools.time import FutureTime, UserFriendlyTime, parse_timestamp_token

UTC = datetime.timezone.utc
PARIS = ZoneInfo("Europe/Paris")
NOW = datetime.datetime(2026, 12, 25, 12, 0, tzinfo=PARIS)


def field(text, now=NOW):
    return FutureTime(text, now=now, tzinfo=PARIS).dt.astimezone(PARIS)


def stamp(dt):
    return f"{dt.astimezone(PARIS):%Y-%m-%d %H:%M}"


async def remind(text, zone=PARIS, now=NOW):
    async def get_tzinfo(_user_id, _client_locale=None):
        return zone

    ctx = types.SimpleNamespace(
        bot=types.SimpleNamespace(reminder=types.SimpleNamespace(get_tzinfo=get_tzinfo)),
        author=types.SimpleNamespace(id=1),
        message=types.SimpleNamespace(created_at=now.astimezone(UTC)),
    )
    return await UserFriendlyTime(default="something").convert(ctx, text)


@pytest.mark.parametrize("text, expected", [
    # French
    ("demain à 18h", "2026-12-26 18:00"),
    ("demain a 18h30", "2026-12-26 18:30"),
    ("Demain, à 18 h 30", "2026-12-26 18:30"),
    ("demain 9:00", "2026-12-26 09:00"),
    ("demain à 18", "2026-12-26 18:00"),
    ("demain vers les 18h", "2026-12-26 18:00"),
    ("demain matin", "2026-12-26 09:00"),
    ("demain soir à 8h", "2026-12-26 20:00"),
    ("à 18h demain", "2026-12-26 18:00"),
    ("18h30 demain", "2026-12-26 18:30"),
    ("après-demain à 9h", "2026-12-27 09:00"),
    ("aujourd’hui à 18h", "2026-12-25 18:00"),
    ("ce soir", "2026-12-25 20:00"),
    ("à 18h", "2026-12-25 18:00"),
    ("à 8h", "2026-12-26 08:00"),
    ("à midi", "2026-12-26 12:00"),
    ("à minuit", "2026-12-26 00:00"),
    ("lundi prochain à 9h", "2026-12-28 09:00"),
    ("lundi 28 décembre à 10h", "2026-12-28 10:00"),
    ("vendredi à 18h", "2027-01-01 18:00"),
    ("le 5 janvier à 9h", "2027-01-05 09:00"),
    ("1er janvier à 0h", "2027-01-01 00:00"),
    ("le 25 décembre à 9h", "2027-12-25 09:00"),
    ("le 05/01 à 9h", "2027-01-05 09:00"),
    ("31/12/2026 20:00", "2026-12-31 20:00"),
    ("le 5 à 9h", "2027-01-05 09:00"),
    ("dans 3 jours", "2026-12-28 12:00"),
    ("dans 3 jours à 9h", "2026-12-28 09:00"),
    ("dans 2h30", "2026-12-25 14:30"),
    ("dans 18h", "2026-12-26 06:00"),
    ("dans deux heures", "2026-12-25 14:00"),
    ("dans une heure et demie", "2026-12-25 13:30"),
    ("dans un quart d'heure", "2026-12-25 12:15"),
    ("dans 1 semaine et 2 jours", "2027-01-03 12:00"),
    ("2 heures", "2026-12-25 14:00"),
    # Spanish
    ("mañana a las 18:00", "2026-12-26 18:00"),
    ("mañana a las 6 de la tarde", "2026-12-26 18:00"),
    ("mañana por la mañana", "2026-12-26 09:00"),
    ("pasado mañana a las 9", "2026-12-27 09:00"),
    ("el 5 de enero de 2027 a las 9:00", "2027-01-05 09:00"),
    ("esta noche a las 9", "2026-12-25 21:00"),
    ("el lunes a las 9", "2026-12-28 09:00"),
    ("en 3 días", "2026-12-28 12:00"),
    ("dentro de dos horas", "2026-12-25 14:00"),
    # Greek
    ("αύριο στις 18:00", "2026-12-26 18:00"),
    ("ΑΥΡΙΟ ΣΤΙΣ 18:00", "2026-12-26 18:00"),
    ("αύριο στις 6 μ.μ.", "2026-12-26 18:00"),
    ("μεθαύριο το πρωί", "2026-12-27 09:00"),
    ("τη Δευτέρα στις 9:00", "2026-12-28 09:00"),
    ("5 Ιανουαρίου στις 9:00", "2027-01-05 09:00"),
    ("σε 3 μέρες", "2026-12-28 12:00"),
    ("σε μία ώρα", "2026-12-25 13:00"),
    # Japanese
    ("明日18時", "2026-12-26 18:00"),
    ("明日の１８時３０分", "2026-12-26 18:30"),
    ("午後6時", "2026-12-25 18:00"),
    ("今夜9時", "2026-12-25 21:00"),
    ("来週月曜日9時", "2026-12-28 09:00"),
    ("1月5日9時半", "2027-01-05 09:30"),
    ("3日後", "2026-12-28 12:00"),
    ("1時間半後", "2026-12-25 13:30"),
    # Chinese, in both ways of writing it
    ("明天下午6点", "2026-12-26 18:00"),
    ("明天下午六點半", "2026-12-26 18:30"),
    ("明天 18:30", "2026-12-26 18:30"),
    ("明天下午6：30", "2026-12-26 18:30"),
    ("后天上午9点一刻", "2026-12-27 09:15"),
    ("大後天中午", "2026-12-28 12:00"),
    ("今晚八点", "2026-12-25 20:00"),
    ("今晚", "2026-12-25 20:00"),
    ("明早8点05分", "2026-12-26 08:05"),
    ("明天凌晨2点", "2026-12-26 02:00"),
    ("中午1点", "2026-12-25 13:00"),
    ("晚上12点", "2026-12-26 00:00"),
    ("周一上午十点", "2026-12-28 10:00"),
    ("週日晚上9點", "2026-12-27 21:00"),
    ("下周一上午9点", "2026-12-28 09:00"),
    ("下個星期五下午3點", "2027-01-01 15:00"),
    ("下下周二14点", "2027-01-05 14:00"),
    ("这周日下午2点", "2026-12-27 14:00"),
    ("1月5号下午3点", "2027-01-05 15:00"),
    ("一月五日 晚上8点", "2027-01-05 20:00"),
    ("2027年3月12日上午11点45分", "2027-03-12 11:45"),
    ("3天后", "2026-12-28 12:00"),
    ("三天後下午五點", "2026-12-28 17:00"),
    ("2个小时后", "2026-12-25 14:00"),
    ("两小时以后", "2026-12-25 14:00"),
    ("一个半小时后", "2026-12-25 13:30"),
    ("半小時後", "2026-12-25 12:30"),
    ("过10分钟", "2026-12-25 12:10"),
    ("晚8点", "2026-12-25 20:00"),
    ("周六晚8点", "2026-12-26 20:00"),
    ("周日晚九点半", "2026-12-27 21:30"),
    ("周六早七点半", "2026-12-26 07:30"),
    ("明天晚上八點十五", "2026-12-26 20:15"),
    ("12/31晚上8点", "2026-12-31 20:00"),
    ("下午6時", "2026-12-25 18:00"),
    ("明天下午6点。", "2026-12-26 18:00"),
    ("1 小时 30 分钟后", "2026-12-25 13:30"),
    ("两周后", "2027-01-08 12:00"),
    ("1个月后", "2027-01-25 12:00"),
    # English is still read by parsedatetime
    ("tomorrow at 6pm", "2026-12-26 18:00"),
    ("in 3 days", "2026-12-28 12:00"),
    ("jan 5 at 9am", "2027-01-05 09:00"),
    ("2026-12-31 20:00", "2026-12-31 20:00"),
    ("10m", "2026-12-25 12:10"),
    ("18h", "2026-12-26 06:00"),
])
def test_a_field_is_read(text, expected):
    assert stamp(field(text)) == expected


@pytest.mark.parametrize("text", [
    "18h30",  # a clock time, or a delay?
    "18h demain",  # "18h" alone is the short form of a delay
    "demain à minuit",  # which end of tomorrow?
    "demain à 25h",
    "demain à 18h75",
    "demain matin à 15h",
    "le 31/02 à 9h",
    "lundi 5 janvier",  # that day is a Tuesday
    "dans 9999 ans",
    "dans quelques jours",
    "la semaine prochaine",
    "demain à 18h ou lundi",
    "ce soir à 2h",
    "1時間",
    "2小时",  # in two hours, or for two hours?
    "明天晚上12点",
    "明天3点",
    "晚上2点",
    "13月1号",
    "每天9点",
    "周一到周五9点",
    "这周一9点",
    "明天6点之前",
    "半天后",
    "一点",
    "κάποτε",
    "mañana a las 6 y media",
])
def test_a_doubtful_field_is_refused(text):
    with pytest.raises(commands.BadArgument):
        field(text)


def test_a_past_hour_today_is_refused():
    with pytest.raises(commands.BadArgument):
        field("aujourd'hui à 9h")


@pytest.mark.parametrize("text, expected, message", [
    ("demain à 18h appeler maman", "2026-12-26 18:00", "appeler maman"),
    ("acheter du pain demain à 18h", "2026-12-26 18:00", "acheter du pain"),
    ("moi demain à 9h le train", "2026-12-26 09:00", "le train"),
    ("dans 3 jours acheter du pain", "2026-12-28 12:00", "acheter du pain"),
    ("demain à 18h film de 2h", "2026-12-26 18:00", "film de 2h"),
    ("mon dentiste demain à 18h", "2026-12-26 18:00", "mon dentiste"),
    ("mon rdv dans 2 heures", "2026-12-25 14:00", "mon rdv"),
    ("8h du matin réveil", "2026-12-26 08:00", "réveil"),
    ("demain 7pm resto", "2026-12-26 19:00", "resto"),
    ("demain midi 11h30 resto", "2026-12-26 11:30", "resto"),
    ("5/1 à 9h dentiste", "2027-01-05 09:00", "dentiste"),
    ("mañana a las 7pm cena", "2026-12-26 19:00", "cena"),
    ("7pm mañana cena", "2026-12-26 19:00", "cena"),
    ("a las 9 mañana llamar", "2026-12-26 09:00", "llamar"),
    ("9:00 de la noche cena", "2026-12-25 21:00", "cena"),
    ("mañana a las 2 del mediodía comer", "2026-12-26 14:00", "comer"),
    ("αύριο στις 18.30 γιατρός", "2026-12-26 18:30", "γιατρός"),
    ("στις 5 Γενάρη στις 9 γιατρός", "2027-01-05 09:00", "γιατρός"),
    ("αύριο 9μμ γιατρός", "2026-12-26 21:00", "γιατρός"),
    ("1/5 9時に歯医者", "2027-01-05 09:00", "歯医者"),
    ("明日の昼11時に歯医者", "2026-12-26 11:00", "歯医者"),
    ("明日9:15に歯医者", "2026-12-26 09:15", "歯医者"),
    ("来週 火曜日 9時 歯医者", "2026-12-29 09:00", "歯医者"),
    ("aprèsdemain à 18h dentiste", "2026-12-27 18:00", "dentiste"),
    ("rappelle-moi demain à 18h de sortir", "2026-12-26 18:00", "sortir"),
    ("recuérdame mañana a las 21:30 cenar", "2026-12-26 21:30", "cenar"),
    ("a las 22:00 cena", "2026-12-25 22:00", "cena"),
    ("a 18h30 dentiste", "2026-12-25 18:30", "dentiste"),
    ("mañana a las 8 p. m. cena", "2026-12-26 20:00", "cena"),
    ("cena 21:30h", "2026-12-25 21:30", "cena"),
    ("acheter PS5 demain à 18h", "2026-12-26 18:00", "acheter PS5"),
    ("demain à 18h 2 cafés", "2026-12-26 18:00", "2 cafés"),
    ("demain rendre le livre à une amie", "2026-12-26 12:00", "rendre le livre à une amie"),
    ("10 min rappeler Paul demain", "2026-12-25 12:10", "rappeler Paul demain"),
    ("tomorrow at 6pm Julio's party", "2026-12-26 18:00", "Julio's party"),
    ("10 min call Julio", "2026-12-25 12:10", "call Julio"),
    ("明日13:00会議", "2026-12-26 13:00", "会議"),
    ("明日18時に夜ご飯を作る", "2026-12-26 18:00", "夜ご飯を作る"),
    ("明日18時の会議", "2026-12-26 18:00", "会議"),
    ("18:30会議", "2026-12-25 18:30", "会議"),
    ("明日の夕方 会議", "2026-12-26 17:00", "会議"),
    # What parsedatetime made of these stays as it was.
    ("15 min before 6pm leave", "2026-12-25 17:45", "leave"),
    ("30 minutes before tomorrow at 9am leave", "2026-12-26 08:30", "leave"),
    ("2 h 15 m nap", "2026-12-25 14:15", "nap"),
    ("2h30min egg", "2026-12-25 14:30", "egg"),
    ("five minutes take a 10 minute break", "2026-12-25 12:05", "take a 10 minute break"),
    ("comprar pan mañana a las 18:00", "2026-12-26 18:00", "comprar pan"),
    ("αύριο στις 18:00 γάλα", "2026-12-26 18:00", "γάλα"),
    ("明日18時に牛乳を買う", "2026-12-26 18:00", "牛乳を買う"),
    ("demain", "2026-12-26 12:00", "something"),
    # The time comes first, whatever the message says after it.
    ("10m rappeler Paul pour demain", "2026-12-25 12:10", "rappeler Paul pour demain"),
    ("tomorrow finir le devoir pour lundi", "2026-12-26 12:00", "finir le devoir pour lundi"),
    ("明天下午6点开会", "2026-12-26 18:00", "开会"),
    ("明天下午6点，开会", "2026-12-26 18:00", "开会"),
    ("提醒我明天下午6點開會", "2026-12-26 18:00", "開會"),
    ("明天下午6点一起吃饭", "2026-12-26 18:00", "一起吃饭"),
    ("明天下午6点到机场接人", "2026-12-26 18:00", "到机场接人"),
    ("明天下午6点左右开会", "2026-12-26 18:00", "开会"),
    ("明天下午6点的会议", "2026-12-26 18:00", "会议"),
    ("下午6点聊天", "2026-12-25 18:00", "聊天"),
    ("10分钟后关火", "2026-12-25 12:10", "关火"),
    ("3天后要交作业", "2026-12-28 12:00", "要交作业"),
    ("明天买牛奶", "2026-12-26 12:00", "买牛奶"),
    ("明天早点起床", "2026-12-26 12:00", "早点起床"),
    ("周一一起吃饭", "2026-12-28 12:00", "一起吃饭"),
    ("明日10点取る", "2026-12-26 12:00", "10点取る"),
    ("周六晚 聚餐", "2026-12-26 20:00", "聚餐"),
    ("周日晚九点半看球", "2026-12-27 21:30", "看球"),
    ("1/5 下午3点 開會", "2027-01-05 15:00", "開會"),
    ("18:00 开会", "2026-12-25 18:00", "开会"),
    ("周一回家", "2026-12-28 12:00", "回家"),
    ("开会，明天下午6点", "2026-12-26 18:00", "开会"),
    ("开会 明天下午6点", "2026-12-26 18:00", "开会"),
    ("關火 10分鐘後", "2026-12-25 12:10", "關火"),
    ("明天 6pm 开会", "2026-12-26 18:00", "开会"),
    ("明日、100点取る", "2026-12-26 12:00", "100点取る"),
    ("tomorrow at 6pm call mom", "2026-12-26 18:00", "call mom"),
    ("call mom tomorrow at 6pm", "2026-12-26 18:00", "call mom"),
])
async def test_a_message_is_split_from_its_time(text, expected, message):
    result = await remind(text)
    assert (stamp(result.dt), result.arg) == (expected, message)


@pytest.mark.parametrize("text", [
    "18h30 dentiste",
    "demain réunion à 18h",
    "demain préparer la grande réunion à 18h",
    "demain à minuit fusée",
    "réunion demain à minuit",
    "attendre 3 jours",
    "du pain",
    # A day named earlier in the message.
    "rdv demain chez le dentiste à 18h",
    "réunion lundi avec Paul à 14h",
    "resto lundi de 8h à 10h",
    "dentiste le 5 janv. à 9h",
    "dentiste le 05.01.2027 à 9h",
    "dentiste premier janvier à 9h",
    "réunion hier à 18h",
    "eau tous les jours à 9h",
    "reunión el lunes con Ana a las 10",
    "σινεμά το βράδυ στις 9",
    "歯医者 5日 9時",
    "歯医者 毎日 9時",
    "dentiste le quinze janvier à 9h",
    "dentiste dans quelques jours à 9h",
    "dentiste début janvier à 9h",
    "resto sam à 20h",
    "réveillon de Noël à 20h",
    "cena el finde a las 21:30",
    "cena los lunes a las 21:30",
    "réunion chaque lundi à 9h",
    "πάρτι Δευτ στις 21:00",
    "歯医者 火 18時",
    "apprendre le piano en 3 semaines",
    "dans 1h moins le quart pain",
    "demain à l'aube pêche",
    "mañana a eso de las 9 dentista",
    # The meeting of tomorrow, or a reminder tomorrow?
    "préparer la réunion de demain à 18h",
    "finir le devoir avant demain",
    # The rest of the time was not read.
    "demain à huit heures dentiste",
    "mañana a las tres dentista",
    "明日九時に歯医者",
    "mañana a las 6 y diez dentista",
    "à 9h dans 3 jours dentiste",
    "à 18h le 5 dentiste",
    "ce soir film à 21h",
    "demain matin appeler le médecin à 10h",
    "demain en soirée dentiste",
    "mañana temprano dentista",
    "lundi 11 dentiste",
    "mardi en huit dentiste",
    "στις 5.1 γιατρός",
    "στις 5 του μήνα γιατρός",
    "明日9時5分前に歯医者",
    "明日の夜中2時に歯医者",
    "明天开会 下午6点",
    "1/3-1/5 出國",
    "1/3、1/5 看診",
    "1/10 前報名",
    "12/28(一)14:00 看診",
    "18:00-20:00 开会",
    "看診12/28 下午2點",
    "倒垃圾 二四六 晚上8點",
    "明天下午六点十五开会",
    "今晚8點3",
    "明天6点差5分",
    "明天6点过5分",
    "明天下午6点半小时会议",
    "周六晚聚餐",
    "明天6pm开会",
    "明天18h开会",
    "明天1830开会",
    "明天下午6开会",
    "明天一早开会",
    "明天午后开会",
    "明天睡前吃药",
    "明天下午6点和8点吃药",
    "明天下午6点或7点吃药",
    "明天下午6点—8点开会",
    "周一、三、五吃药",
    "周一和周三吃药",
    "开会 周5 下午3点",
    "下午3点开会 周5",
    "開會 聽日 下午6點",
    "吃药 每2天 18:00",
    "吃药 隔天 18:00",
    "打卡 工作日 9:00",
    "开会 12.31 晚上8点",
    "开会 第二天 下午3点",
    "18:00 开会 明天",
    "6pm 开会 明天",
    "还款 月底 18:00",
    "tomorrow 下午3点 开会",
    "12点睡觉",
    "周五下午3点开会",
    "明晚凌晨1点",
    "过两天联系他",
    "加班到 明天下午6点",
    "叫我 10、 15 分钟后",
    "吃饭 农历 1月5号",
    "明天10点名",
    "週一回ジム",
    "明天下午6点 10 个人吃饭",
    "明天开会下午6点",
    "明天下午6点到8点开会",
    "明天下午6点10个人吃饭",
    "明天下午6点20分钟会议",
    "吃药 每天 18:00",
    "周一到周五 9:00 开会",
    "周二三 9:00 开会",
    "明天之前交作业",
    "半天后开会 18:00",
    "除夕晚上8点吃饭",
    "晚上8点吃饭 除夕",
    "晚上8点开会 5号",
    "一点都不难",
    "10点心",
    "dans 2h 30 pompes",
    "dans 1 heure 30 appeler maman",
    "dans 2 heures trente appeler maman",
    "dans ½ heure pain",
    "5 nov. 9h dentiste",
    # On a 12-hour clock, which half of the day?
    "a las 3 comer",
    "mañana a las 3 comer",
    "a las 9 cena",
    "demain après-midi à 10h dentiste",
    # Not a time in English either.
    "a 6 pm call with Bob tomorrow",
])
async def test_a_doubtful_message_is_refused(text):
    with pytest.raises(commands.BadArgument):
        await remind(text)


async def test_the_refusal_is_in_the_members_language():
    with i18n.locale("fr"):
        with pytest.raises(commands.BadArgument, match='"demain à 18h"'):
            await remind("18h30 dentiste")


async def test_only_a_clock_time_says_it_needed_a_zone():
    assert (await remind("demain à 18h x")).clock
    assert (await remind("tomorrow at 6pm x")).clock
    for text in ("dans 3 jours x", "dans 2h x", "10m x", "in 3 days x", "in 2 hours x"):
        assert not (await remind(text)).clock


async def test_the_members_zone_decides_the_instant():
    tokyo = (await remind("明日18時", ZoneInfo("Asia/Tokyo"))).dt
    assert tokyo.astimezone(datetime.timezone.utc).hour == 9
    paris = (await remind("demain à 18h")).dt
    assert paris.astimezone(datetime.timezone.utc).hour == 17


def test_the_clock_change():
    # Paris goes from 02:00 to 03:00 on 2027-03-28.
    eve = datetime.datetime(2027, 3, 27, 12, 0, tzinfo=PARIS)
    assert field("demain à 12h", eve).astimezone(datetime.timezone.utc).hour == 10
    # "in one day" keeps the hour, "in 24 hours" is 24 real hours.
    assert stamp(field("dans 1 jour", eve)) == "2027-03-28 12:00"
    assert stamp(field("dans 24 heures", eve)) == "2027-03-28 13:00"


@pytest.mark.parametrize("text", [
    "24h", "24 heures", "dans 24 heures", "in 24 hours", "1440 minutes", "in 23 hours and 60 minutes",
])
@pytest.mark.parametrize("day", ["2027-03-27", "2026-10-24"])
async def test_a_delay_is_real_time_across_a_clock_change(text, day):
    now = datetime.datetime.fromisoformat(f"{day}T20:00").replace(tzinfo=PARIS)
    waited = FutureTime(text, now=now, tzinfo=PARIS).dt.astimezone(UTC) - now.astimezone(UTC)
    assert waited == datetime.timedelta(hours=24)


@pytest.mark.parametrize("fold", [0, 1])
@pytest.mark.parametrize("text", ["20m", "20 min", "dans 20 minutes", "in 20 minutes", "20分後"])
async def test_a_delay_in_the_hour_that_comes_twice(text, fold):
    now = datetime.datetime(2026, 10, 25, 2, 50, tzinfo=PARIS, fold=fold)
    soon = datetime.timedelta(minutes=20)
    dt = FutureTime(text, now=now, tzinfo=PARIS).dt
    assert dt.astimezone(UTC) - now.astimezone(UTC) == soon
    for message in (f"{text} pain", f"pain {text}"):
        if message.startswith("pain") and text in ("20m", "20 min", "20分後"):
            continue
        result = await remind(message, now=now)
        assert (result.dt.astimezone(UTC) - now.astimezone(UTC), result.arg) == (soon, "pain")


def test_positions_are_those_of_the_original_text():
    text = "Été à Paris, demain à 18h"
    found = time_words.read_end(text, NOW)
    assert text[found.begin:found.end] == "demain à 18h"


@pytest.mark.parametrize("text", [
    "demain " + "à 5 km " * 500,
    "demain" + " " * 3000 + "x",
    "dans 3 jours" + "\n" * 3000 + "x",
    "tomorrow" + " " * 3000 + "x",
    "x" + " " * 3000 + "x",
    "demain" + " , " * 1000 + "x",
])
async def test_a_long_message_does_not_hold_the_bot(text):
    started = time.perf_counter()
    for read in (remind, lambda text: asyncio.to_thread(field, text)):
        try:
            await read(text)
        except commands.BadArgument:
            pass
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize("text", ["31/12/9999 23:00", "9999年12月31日23時", "<t:99999999999999>"])
def test_no_crash_on_odd_input(text):
    west = datetime.datetime(2026, 12, 25, 12, tzinfo=ZoneInfo("America/New_York"))
    try:
        FutureTime(text, now=west, tzinfo=west.tzinfo)
    except commands.BadArgument:
        pass


def test_the_same_day_of_the_month_is_today_while_its_hour_is_ahead():
    now = datetime.datetime(2027, 1, 5, 0, 30, tzinfo=PARIS)
    assert stamp(field("le 5 à 9h", now)) == "2027-01-05 09:00"
    assert stamp(field("le 5 à 9h", now.replace(hour=10))) == "2027-02-05 09:00"


def test_next_tuesday_on_a_monday_is_not_guessed():
    monday = datetime.datetime(2026, 12, 28, 12, tzinfo=PARIS)
    with pytest.raises(commands.BadArgument):
        field("mardi prochain à 9h", monday)
    assert stamp(field("mardi à 9h", monday)) == "2026-12-29 09:00"


async def test_a_date_is_month_first_in_japanese():
    with i18n.locale("ja"):
        assert stamp(field("1/5 15:00")) == "2027-01-05 15:00"
        assert stamp((await remind("1/5 会議")).dt) == "2027-01-05 12:00"


async def test_what_reads_differently_in_english_is_asked_again():
    """5/1 and "20h" keep their meaning in English only."""
    assert stamp(field("5/1")) == "2027-05-01 12:00"
    assert (await remind("20h dinner")).arg == "dinner"
    with i18n.locale("fr"):
        for text in ("5/1", "05/01/2027 09:00", "18h", "mon anniversaire", "mar"):
            with pytest.raises(commands.BadArgument):
                field(text)
        for text in (
            "20h dîner", "dîner 20h", "dentiste 5/1", "mon loyer", "mon rdv 14:30", "mar 5 dentiste",
            "2026-12-31 à 18h x", "2main à 18h rdv",
        ):
            with pytest.raises(commands.BadArgument):
                await remind(text)
        assert (await remind("tomorrow at 6pm call Paul")).arg == "call Paul"
        assert stamp(field("5/1 à 9h")) == "2027-01-05 09:00"
        assert stamp(field("12h")) == "2026-12-26 00:00"
        assert (await remind("2h dodo")).arg == "dodo"
        assert stamp((await remind("rdv 5/1/2027 à 9h")).dt) == "2027-01-05 09:00"


# The examples shown to members, which used to be read at the wrong hour.
_BACKTICKED = (
    "I couldn't understand that time. Try something like "
    "`10m`, `tomorrow at 6pm`, or `in 3 days`.",
    "I couldn't understand that time. Try something like "
    "`2h`, `tomorrow at 9am`, or `in 3 days`.",
    "I'm not sure when you mean. Write the whole time first, like "
    '"tomorrow at 6pm" or "in 3 days", then your message.',
)
_PLACEHOLDERS = (
    "e.g. 10m, tomorrow at 6pm, or a <t:...> tag",
    "e.g. 2h, tomorrow at 9am, or a <t:...> tag",
)


@pytest.mark.parametrize("locale", sorted(i18n.LOCALES))
def test_every_example_shown_is_understood(locale):
    with i18n.locale(locale):
        shown = [re.findall(r"[`\"「]([^`\"「」]+)[`\"」]", i18n._(text)) for text in _BACKTICKED]
        hints = [re.split(r"[,、，]", i18n._(text))[1].strip() for text in _PLACEHOLDERS]
    assert [len(examples) for examples in shown] == [3, 3, 2]
    evening, days = "2026-12-26 18:00", "2026-12-28 12:00"
    assert [stamp(field(text)) for text in shown[0]] == ["2026-12-25 12:10", evening, days]
    assert [stamp(field(text)) for text in shown[1]] == ["2026-12-25 14:00", "2026-12-26 09:00", days]
    assert [stamp(field(text)) for text in shown[2]] == [evening, days]
    assert [stamp(field(text)) for text in hints] == [evening, "2026-12-26 09:00"]


@pytest.mark.parametrize("text", ["(tomorrow at 6pm) pay rent", '"tomorrow at 6pm pay rent'])
async def test_a_time_in_odd_quotes_is_refused_in_the_members_language(text):
    with i18n.locale("fr"), pytest.raises(commands.BadArgument) as refused:
        await remind(text)
    assert "Je ne suis pas s\u00fbre" in str(refused.value)


@pytest.mark.parametrize("hour, text, expected", [
    (9, "tonight call", "2026-12-25 21:00"),
    (14, "tonight call", "2026-12-25 21:00"),
    (14, "call tonight", "2026-12-25 21:00"),
    # 2026-12-25 is a Friday: the library alone answers Monday.
    (14, "this evening call", "2026-12-25 18:00"),
    (14, "this evening at 8pm call", "2026-12-25 20:00"),
    (14, "call this evening", "2026-12-25 18:00"),
    (14, "call this evening at 8pm", "2026-12-25 20:00"),
    (9, "this afternoon call", "2026-12-25 13:00"),
    (9, "at noon call", "2026-12-25 12:00"),
    (14, "at noon call", "2026-12-26 12:00"),
    (9, "midnight call", "2026-12-26 00:00"),
    (22, "at midnight call", "2026-12-26 00:00"),
    (14, "tomorrow night call", "2026-12-26 21:00"),
])
async def test_a_part_of_the_day_is_the_next_one(hour, text, expected):
    with i18n.locale("en"):
        result = await remind(text, now=NOW.replace(hour=hour))
    assert (stamp(result.dt), result.arg) == (expected, "call")


@pytest.mark.parametrize("text, expected, message", [
    ("in 2 hours call mom about this evening", "2026-12-25 16:00", "call mom about this evening"),
    ("in 3 days check the plan for this evening", "2026-12-28 14:00", "check the plan for this evening"),
    ("2h what to wear this evening", "2026-12-25 16:00", "what to wear this evening"),
    ("tomorrow at 6pm finish what I began this morning", "2026-12-26 18:00",
     "finish what I began this morning"),
])
async def test_the_time_comes_first_and_the_message_is_left_alone(text, expected, message):
    with i18n.locale("en"):
        result = await remind(text, now=NOW.replace(hour=14, minute=0))
    assert (stamp(result.dt), result.arg) == (expected, message)


@pytest.mark.parametrize(
    "text",
    [
        "this evening at 8 call mom",
        "this morning's notes in 2 hours",
        "call mom at 9pm this evening",
        "9pm this evening call mom",
        "call mom at 8 this evening",
    ],
)
async def test_a_part_of_the_day_followed_by_more_is_not_guessed(text):
    with i18n.locale("en"), pytest.raises(commands.BadArgument):
        await remind(text, now=NOW.replace(hour=14))


@pytest.mark.parametrize("hour, text, expected", [
    (9, "midnight", "2026-12-26 00:00"),
    (14, "noon", "2026-12-26 12:00"),
    (19, "this evening", "2026-12-26 18:00"),
    (22, "tonight", "2026-12-26 21:00"),
])
def test_the_form_takes_the_next_one_too(hour, text, expected):
    with i18n.locale("en"):
        assert stamp(field(text, now=NOW.replace(hour=hour))) == expected


@pytest.mark.parametrize("text", ["this evening at 8", "9pm this evening"])
def test_the_form_never_moves_a_typed_hour_to_tomorrow_evening(text):
    with i18n.locale("en"):
        with pytest.raises(commands.BadArgument):
            field(text, now=NOW.replace(hour=19, minute=30))


async def test_this_evening_stays_in_the_words_of_the_reminder():
    with i18n.locale("en"):
        result = await remind("tomorrow at 9am finish this evening dress")
    assert (stamp(result.dt), result.arg) == ("2026-12-26 09:00", "finish this evening dress")


@pytest.mark.parametrize("text, expected", [
    ("this evening", "2026-12-25 18:00"),
    ("this evening at 8pm", "2026-12-25 20:00"),
    ("tonight", "2026-12-25 21:00"),
])
def test_the_form_reads_this_evening_as_today(text, expected):
    with i18n.locale("en"):
        assert stamp(field(text)) == expected


@pytest.mark.parametrize("text, minutes, message", [
    ("1h 30m pizza", 90, "pizza"),
    ("1d 2h pizza", 26 * 60, "pizza"),
    ("2h 30min pizza", 150, "pizza"),
    ("1 hour and 30 minutes pizza", 90, "pizza"),
    ("1 day, 2 hours, 5 minutes pizza", 26 * 60 + 5, "pizza"),
    ("1w 1d pizza", 8 * 24 * 60, "pizza"),
    ("me 1h 30m pizza", 90, "pizza"),
    ("1h 30m", 90, "something"),
    # Only the first part is the delay.
    ("1h pizza", 60, "pizza"),
    ("1h 30 minutes of yoga", 60, "30 minutes of yoga"),
    ("1h 2 days of work", 60, "2 days of work"),
    ("10m 3 meetings", 10, "3 meetings"),
    ("2h 100m dash", 120, "100m dash"),
    ("1h 5 minute break", 60, "5 minute break"),
    ("1w 3 day trip to Rome", 7 * 24 * 60, "3 day trip to Rome"),
    ("1h 30m² garage", 60, "30m² garage"),
    # The end of the time, not the message.
    ("1 day 2 hours from now", 26 * 60, "something"),
    ("1 day 2 hours 5 minutes from now", 26 * 60 + 5, "something"),
])
async def test_a_delay_in_several_parts_is_read_whole(text, minutes, message):
    result = await remind(text)
    assert result.dt - NOW == datetime.timedelta(minutes=minutes)
    assert result.arg == message


@pytest.mark.parametrize("text, expected", [
    ("1 week 2 days at 6pm call mom", "2027-01-03 18:00"),
    ("1 week 2 days 3 hours at 6pm call mom", "2027-01-03 18:00"),
    ("1 week 2 days at midnight call mom", "2027-01-03 00:00"),
])
async def test_a_clock_time_after_a_long_delay_is_kept(text, expected):
    with i18n.locale("en"):
        result = await remind(text)
    assert (stamp(result.dt), result.arg) == (expected, "call mom")


@pytest.mark.parametrize("locale", ["fr", "es", "el", "ja", "zh_CN", "zh_TW"])
async def test_20h_then_minutes_stays_unclear_outside_english(locale):
    with i18n.locale(locale):
        for asked in ("", "rappelle-moi ", "me "):
            with pytest.raises(commands.BadArgument):
                await remind(asked + "20h 10 min pause")


@pytest.mark.parametrize("word", ["1-", "1-1 ", "5pm ", "10:10 ", "mon ", "1h ", "2026-", "this ", "a1-", "3天", "下午3点", "明天 ", "3/4-", "半", "十"])
async def test_a_text_full_of_dates_does_not_freeze_the_bot(word):
    text = (word * 6000)[:6000]
    started = time.perf_counter()
    for read in (lambda: remind(text), lambda: remind("x " + text), lambda: remind(text + " x")):
        with contextlib.suppress(commands.BadArgument):
            await read()
    with pytest.raises(commands.BadArgument):
        field(text)
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("size", [100, 380, 420, 3000])
async def test_a_long_message_keeps_its_time_and_all_its_words(size):
    story = ("the notes of our reading club " * 200)[:size].strip()
    for text in (f"tomorrow at 6pm {story}", f"{story} tomorrow at 6pm"):
        result = await remind(text)
        assert (stamp(result.dt), result.arg) == ("2026-12-26 18:00", story)
    with pytest.raises(commands.BadArgument):
        await remind(f"{story} tomorrow at 6pm {story}")


LINK = "https://cdn.example.com/" + "a1-_/" * 80


@pytest.mark.parametrize("said, when", [
    ("tomorrow at 6pm", "2026-12-26 18:00"),
    ("may 5 at 6pm", "2027-05-05 18:00"),
    ("in 3 days", "2026-12-28 12:00"),
    ("this evening", "2026-12-25 18:00"),
])
@pytest.mark.parametrize("rest", [
    LINK, f"{'some words ' * 20}\n{LINK}", f"{LINK}\n{'some words ' * 20}".strip(), "\n".join(["milk"] * 120), "本を読む" * 120,
], ids=["link", "words, link", "link, words", "list", "japanese"])
async def test_a_time_beside_a_long_link_is_read_whole(said, when, rest):
    for text in (f"{said}\n{rest}", f"{rest}\n{said}"):
        result = await remind(text)
        assert (stamp(result.dt), result.arg.strip()) == (when, rest)


@pytest.mark.parametrize("text", [
    "5pm after " * 18, "5pm after " * 18 + "word " * 1000, "word " * 1000 + "5pm after " * 18,
    "ago " * 24, "5 ago " * 16, "/\u0130from now " * 16, ("this evening " + "1-1 " * 100)[:400],
])
async def test_a_short_text_that_parsedatetime_reads_again_and_again_is_refused(text):
    started = time.perf_counter()
    for read in (remind, lambda text: asyncio.to_thread(field, text)):
        with pytest.raises(commands.BadArgument):
            await read(text)
    assert time.perf_counter() - started < 1


async def test_a_message_may_use_several_of_the_words_that_are_counted():
    said = "tomorrow at 6pm tell them this: after lunch or before the next class, not last week nor from this one"
    result = await remind(said)
    assert (stamp(result.dt), result.arg) == ("2026-12-26 18:00", said[16:])


@pytest.mark.parametrize("text", ["999999999999999999 months", "12/31/9999 tomorrow", "9999-1-3 1.1", "tomorrow 12/31/9999", "after jan 9999", "12/31/9999 11pm"])
async def test_a_year_at_the_end_of_the_calendar_is_refused(text):
    west = ZoneInfo("America/New_York")
    with pytest.raises(commands.BadArgument):
        await remind(text)
    with pytest.raises(commands.BadArgument):
        FutureTime(text, now=NOW.astimezone(west), tzinfo=west)


def test_a_pasted_time_at_the_start_of_the_calendar_is_refused():
    assert parse_timestamp_token("<t:-62135596800>") is None


def test_a_time_field_is_no_longer_than_what_the_forms_accept():
    started = time.perf_counter()
    with pytest.raises(commands.BadArgument):
        field("next week, " * 18 + "n")
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize("said, when", [
    ("tomorrow at 6pm", "2026-12-26 18:00"),
    ("december 31 at 11pm", "2026-12-31 23:00"),
    ("jan 3 2027 at 7:15pm", "2027-01-03 19:15"),
    ("2027-01-15 18:00", "2027-01-15 18:00"),
    ("in 3 days", "2026-12-28 12:00"),
])
async def test_no_length_cuts_the_time_in_two(said, when):
    words = "call mum about the birthday cake she wants chocolate and ask the club if the room is ready " * 6
    for size in (*range(170, 235), *range(380, 425)):
        story = words[:size].strip()
        for text in (f"{said} {story}", f"{story} {said}"):
            result = await remind(text)
            assert (stamp(result.dt), result.arg) == (when, story), text
