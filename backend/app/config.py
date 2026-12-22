"""Настройки слоя данных. Всё, что зависит от окружения, — только здесь."""
import os

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data"))
DB_PATH = os.path.join(DATA_DIR, "rm.sqlite3")
# файл-флаг блокировки источников (по одному имени в строке или через запятую);
# читается сборщиком на каждом такте, перезапуск не нужен
DISABLED_FILE = os.path.join(DATA_DIR, "disabled_sources")
HEARTBEAT_FILE = os.path.join(DATA_DIR, "collector.heartbeat")

# --- Реал в разных источниках (канонические id — FotMob) ---
TEAM_ID = 8633
SOFA_TEAM_ID = 2829
ESPN_TEAM_ID = "86"

# 4 турнира сезона: FotMob id → id/слаги в других источниках
LEAGUES = {
    87: {"name": "LaLiga", "sofa": 8, "espn": "esp.1"},
    42: {"name": "Champions League", "sofa": 7, "espn": "uefa.champions"},
    138: {"name": "Copa del Rey", "sofa": 329, "espn": "esp.copa_del_rey"},
    139: {"name": "Super Cup", "sofa": 213, "espn": "esp.super_cup"},
}
SOFA_TO_FM_LEAGUE = {v["sofa"]: k for k, v in LEAGUES.items()}
ESPN_TO_FM_LEAGUE = {v["espn"]: k for k, v in LEAGUES.items()}
TABLE_LEAGUES = (87, 42)  # таблицы: Ла Лига и ЛЧ

SOURCE_ORDER = ("fotmob", "sofascore", "espn", "livescore")

SOFA_PROXY = os.environ.get("SOFA_PROXY", "socks5h://127.0.0.1:1080")
# t.me / CDN Telegram (аватары) с сервера в России напрямую не открываются — тот же туннель
TG_PROXY = os.environ.get("TG_PROXY", SOFA_PROXY)
UA = os.environ.get(
    "HTTP_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0 Safari/537.36",
)


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


# --- расписание (секунды) ---
TEAM_INTERVAL = _int("TEAM_INTERVAL", 720)          # команда/календарь/таблицы: 12 мин
LIVE_INTERVAL = _int("LIVE_INTERVAL", 12)           # детали матча в окне: 12 с
IDLE_MATCH_INTERVAL = _int("IDLE_MATCH_INTERVAL", 1800)  # последний/следующий вне окна: 30 мин
MAPPING_INTERVAL = _int("MAPPING_INTERVAL", 6 * 3600)    # сопоставление id с другими источниками
NEWS_INTERVAL = _int("NEWS_INTERVAL", 600)          # новости (RSS): 10 мин
VIDEO_INTERVAL = _int("VIDEO_INTERVAL", 900)        # видео YouTube (RSS канала): 15 мин
NEWS_OG_PER_CYCLE = _int("NEWS_OG_PER_CYCLE", 6)    # сколько страниц Sports.ru открыть за цикл ради картинки
# тексты статей: заранее — не больше N за цикл новостей и только вне окна матча; по заявке API
# (человек открыл новость) — сразу, но не больше ARTICLE_RATE_PER_MIN страниц в минуту на все сайты
ARTICLE_PER_CYCLE = _int("ARTICLE_PER_CYCLE", 8)
ARTICLE_RATE_PER_MIN = _int("ARTICLE_RATE_PER_MIN", 10)
ARTICLE_RETRY = _int("ARTICLE_RETRY", 1800)          # не вышло — повтор не раньше чем через 30 мин
ARTICLE_MAX_TRIES = _int("ARTICLE_MAX_TRIES", 3)     # после 3 неудач — только лид и ссылка на источник
# карточки игроков: свои — заранее раз в 6 ч, чужие — по заявке API, кэш 24 ч
PLAYER_INTERVAL = _int("PLAYER_INTERVAL", 6 * 3600)
PLAYER_FOREIGN_TTL = _int("PLAYER_FOREIGN_TTL", 24 * 3600)
PLAYER_RATE_PER_MIN = _int("PLAYER_RATE_PER_MIN", 10)   # не больше N игроков в минуту (все источники вместе)
AVATAR_INTERVAL = _int("AVATAR_INTERVAL", 5)            # как часто смотреть очередь аватаров
SETTLE_INTERVAL = _int("SETTLE_INTERVAL", 600)          # фоновый проход начисления очков прогнозов: 10 мин
PLAYER_FAIL_RETRY = _int("PLAYER_FAIL_RETRY", 600)      # не нашли / все упали — повтор не раньше чем через 10 мин
# прогрев кэша эмблем nginx (app/crests.py): запросы идут на наш же сайт
CREST_WARM_BASE = os.environ.get("CREST_WARM_BASE", "https://realmadridfan.ru")
CREST_REWARM = _int("CREST_REWARM", 7 * 86400)  # уже прогретую — раз в неделю (кэш nginx 30 дн.)
CREST_RETRY = _int("CREST_RETRY", 3600)         # FotMob не отдал — повтор через час
# --- экран матча: редкие дополнительные запросы FotMob (сборщик tick_extras, клиент fotmob_extra) ---
INSIGHTS_INTERVAL = _int("INSIGHTS_INTERVAL", 2 * 3600)          # «Интересные факты» до матча: раз в 2 ч
INSIGHTS_LIVE_INTERVAL = _int("INSIGHTS_LIVE_INTERVAL", 3600)     # в окне матча — не чаще раза в час
INSIGHTS_AHEAD = _int("INSIGHTS_AHEAD", 36 * 3600)                # файл появляется примерно за сутки до матча
ROUND_LIVE_INTERVAL = _int("ROUND_LIVE_INTERVAL", 60)             # матчи тура: раз в минуту, пока тур идёт
ROUND_IDLE_INTERVAL = _int("ROUND_IDLE_INTERVAL", 2 * 3600)       # иначе — раз в 2 ч
ROUND_BEFORE = _int("ROUND_BEFORE", 3600)                          # «тур идёт» — за час до ближайшего матча тура
ROUND_LEAGUES = (87, 42)                                           # только Ла Лига и ЛЧ
VOTE_INTERVAL = _int("VOTE_INTERVAL", 600)                        # голоса FotMob до матча: 10 мин
VOTE_LIVE_INTERVAL = _int("VOTE_LIVE_INTERVAL", 300)              # в лайве: 5 мин; после свистка — один финальный
VOTE_AHEAD = _int("VOTE_AHEAD", 3 * 86400)
LTC_INTERVAL = _int("LTC_INTERVAL", 30)                           # текстовая трансляция в лайве: 30 с (не каждые 12)
LTC_PRE_INTERVAL = _int("LTC_PRE_INTERVAL", 600)                  # в окне до начала (составы, превью): 10 мин
EXTRA_FINAL_DELAY = _int("EXTRA_FINAL_DELAY", 120)                # финальный снимок — через 2 мин после «завершён»
EXTRA_FAIL_BACKOFF = _int("EXTRA_FAIL_BACKOFF", 600)              # эндпоинт не ответил — повтор не раньше чем через 10 мин
EXTRA_EMPTY_BACKOFF = _int("EXTRA_EMPTY_BACKOFF", 600)            # у FotMob пока нет данных (404/пусто) — тоже не чаще раза в 10 мин
EXTRA_PER_TICK = _int("EXTRA_PER_TICK", 2)                        # не больше N таких запросов за такт
# «Кто победит?»: наш агрегат исходов из прогнозов показываем, когда прогнозов не меньше N
POLL_MIN_PREDICTIONS = _int("POLL_MIN_PREDICTIONS", 10)

WINDOW_BEFORE = 75 * 60        # окно матча открывается за 75 мин до начала
WINDOW_AFTER_START = 150 * 60  # ~2,5 ч после старта, если «завершён» ещё не видели
WINDOW_AFTER_FINISH = 30 * 60  # после «завершён» — ещё 30 мин на добор оценок и статистики
WINDOW_HARD_CAP = 4 * 3600     # предохранитель: дольше 4 ч от старта не держим лайв-режим

# --- полнота снимка матча ---
# завершённый матч: более полный снимок (больше пунктов available) не заменяем более бедным,
# пока он моложе KEEP_FULL_DAYS (исключение — изменились счёт или статус)
KEEP_FULL_DAYS = _int("KEEP_FULL_DAYS", 14)
# идущий матч: блоков, которых нет в свежем снимке (оценки, xG, давление, удары, статистика),
# берём из прошлого снимка того же матча, если сами блоки не старше LIVE_BORROW_MAX_AGE секунд
LIVE_BORROW_MAX_AGE = _int("LIVE_BORROW_MAX_AGE", 10 * 60)

# --- машинный перевод RU→EN для ?lang=en (app/translate.py, бесплатный эндпоинт Google без ключа) ---
# С VPS translate.googleapis.com открывается напрямую (и из bridge-сети API, и из сети хоста), прокси не нужен.
# TRANSLATE_PROXY — на случай блокировки: http(s)://…; выключить перевод — DISABLED_SOURCES=gtranslate.
TRANSLATE_PROXY = os.environ.get("TRANSLATE_PROXY", "")
TRANSLATE_TIMEOUT = float(os.environ.get("TRANSLATE_TIMEOUT", "8"))
TRANSLATE_INTERVAL = _int("TRANSLATE_INTERVAL", 60)        # сборщик: заголовки/анонсы/факты — раз в минуту
TRANSLATE_BATCH = _int("TRANSLATE_BATCH", 20)              # коротких текстов в одном запросе
TRANSLATE_RATE_PER_MIN = _int("TRANSLATE_RATE_PER_MIN", 10)  # запросов в минуту из сборщика
TRANSLATE_PER_TICK = _int("TRANSLATE_PER_TICK", 3)         # запросов за один проход сборщика
TRANSLATE_NEWS_N = _int("TRANSLATE_NEWS_N", 60)            # сколько свежих новостей переводить заранее
# текст статьи: API переводит по первому запросу ?lang=en, укладываясь в этот бюджет (секунды на всю статью)
TRANSLATE_ARTICLE_BUDGET = float(os.environ.get("TRANSLATE_ARTICLE_BUDGET", "6"))
TRANSLATE_ARTICLE_RETRY = _int("TRANSLATE_ARTICLE_RETRY", 120)       # не вышло — эту статью не раньше чем через 2 мин
TRANSLATE_ARTICLE_RATE_PER_MIN = _int("TRANSLATE_ARTICLE_RATE_PER_MIN", 6)  # статей в минуту на процесс API

# --- очистка (раз в сутки в сборщике) ---
CLEANUP_INTERVAL = _int("CLEANUP_INTERVAL", 24 * 3600)
ARTICLE_TEXT_TTL_DAYS = _int("ARTICLE_TEXT_TTL_DAYS", 90)     # тексты статей; сами новости в ленте остаются
AVATAR_TTL_DAYS = _int("AVATAR_TTL_DAYS", 180)                 # аватар пользователя, который давно не заходил
FOREIGN_PLAYER_TTL_DAYS = _int("FOREIGN_PLAYER_TTL_DAYS", 30)  # снимки карточек чужих игроков
VISIT_DAYS_TTL_DAYS = _int("VISIT_DAYS_TTL_DAYS", 400)        # посещения по дням (visit_days, app/visits.py)
TRANSLATION_TTL_DAYS = _int("TRANSLATION_TTL_DAYS", 90)       # кэш переводов (как тексты статей)

# --- надёжность источников ---
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "10"))
SOFA_TIMEOUT = float(os.environ.get("SOFA_TIMEOUT", "15"))
BREAKER_THRESHOLD = _int("BREAKER_THRESHOLD", 3)   # подряд ошибок до размыкания
BREAKER_COOLDOWN = _int("BREAKER_COOLDOWN", 60)    # первая пауза, дальше удваивается
BREAKER_MAX_COOLDOWN = _int("BREAKER_MAX_COOLDOWN", 900)

# --- добавки к матчу (app/blend.py): BSD и погода ---
ENRICH_TIMEOUT = _int("ENRICH_TIMEOUT", 6)          # дольше матч добавок не ждёт
BSD_LIVE_INTERVAL = _int("BSD_LIVE_INTERVAL", 60)   # оценки, xG и давление в лайве
# номер матча, которого нет у FotMob: база + id ESPN (в JS безопасно, с id FotMob не пересекается)
ESPN_ID_BASE = 9_000_000_000

# отладка лайва на любом матче: id FotMob через запятую — сборщик считает их «в окне»
DEBUG_LIVE_MATCHES = [int(x) for x in os.environ.get("DEBUG_LIVE_MATCH", "").replace(" ", "").split(",") if x.isdigit()]


def disabled_sources() -> set[str]:
    """Источники, выключенные переменной DISABLED_SOURCES или файлом-флагом."""
    names = set(filter(None, os.environ.get("DISABLED_SOURCES", "").replace(" ", "").lower().split(",")))
    try:
        with open(DISABLED_FILE, encoding="utf-8") as f:
            names |= set(filter(None, f.read().replace(",", "\n").lower().split()))
    except OSError:
        pass
    return names
