"""Сборщик: отдельный процесс (контейнер rm-v2-collector, network_mode: host).

Опрашивает источники по расписанию, нормализует и пишет снимки в SQLite.
API во внешние источники не ходит никогда — только читает эти снимки.

  python -m app.collector                       # демон
  python -m app.collector once team|mapping     # один цикл команды / сопоставления id
  python -m app.collector once news|videos      # один цикл новостей (RSS) / видео (YouTube)
  python -m app.collector once articles         # тексты статей для новостей из снимка (до ARTICLE_PER_CYCLE)
  python -m app.collector once match <id>       # один цикл матча (цепочка источников)
  python -m app.collector once extras <id>      # факты, тур, голоса, трансляция матча — по одному запросу
  python -m app.collector once player <id>      # карточка игрока (FotMob → SofaScore)
  python -m app.collector once players          # все игроки состава Реала (с лимитом в минуту)
  python -m app.collector once avatars          # заявки на аватары пользователей (t.me через туннель)
  python -m app.collector once settle           # начислить очки прогнозов за сыгранные матчи
  python -m app.collector once cleanup          # суточная очистка (старые тексты статей, аватары, чужие игроки)
  python -m app.collector once crests           # прогреть кэш nginx эмблемами команд из таблиц и календаря
  python -m app.collector once translate        # перевести на английский заголовки/анонсы/факты (для ?lang=en)
  python -m app.collector live <id> [--cycles 6] [--interval 12]   # режим матча на любом матче
  python -m app.collector find-live             # идущие сейчас матчи по FotMob

Цепочка для каждого типа данных: FotMob → SofaScore → ESPN → LiveScore
(LiveScore — только для матча). Первый удачный источник пишет снимок;
если упали все — снимок не трогаем, API отдаёт последний удачный с возрастом.
"""
import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from . import avatars, blend, bot, broadcast, cleanup, config, crests, own_stats, reminders, store, translate
from .predictions import db as predictions_db
from .predictions.service import PredictionService, utcnow
from .predictions.snapshot_provider import SnapshotProvider
from .model import compute_available, img_player, iso_utc, name_key, same_person, same_team, ts
from .sources import article, bsd, espn, fotmob, livescore, media, sofascore, weather
from .sources.base import NotFound, SourceError

BACKFILL_EVERY = 4.0  # секунд между докачкой старых матчей
DEMAND_POLL = 0.3     # как часто смотрим заявки API «человек открыл матч без снимка» (отдельная задача)
DEMAND_RETRY = 30.0   # источники не ответили — ту же заявку не повторяем чаще (клиент опрашивает раз в секунду)

log = logging.getLogger("collector")

SOFA_NEXT_PAGES = 5   # страниц team/…/events/next за раз — с запасом (сезон помещается в 2)


def _ymd(iso: str, sep: str = "") -> str:
    return iso[:10].replace("-", sep)


class Collector:
    def __init__(self, conn):
        self.conn = conn
        self.fm = fotmob.FotMob()
        self.ss = sofascore.SofaScore()
        self.es = espn.ESPN()
        self.ls = livescore.LiveScore()
        # добавки к матчу (app/blend.py): в цепочку не входят, их отказ матч не роняет
        self.bsd = bsd.BSD()
        self.meteo = weather.OpenMeteo()
        self.adds: dict[tuple, tuple] = {}        # (источник, id, часть) → (когда, данные)
        self.adding: dict[tuple, asyncio.Task] = {}   # то же, что качается прямо сейчас
        self.sources = {"fotmob": self.fm, "sofascore": self.ss, "espn": self.es, "livescore": self.ls}
        self.match_due: dict[str, float] = {}     # id → когда обновлять
        self.match_cycle: dict[str, int] = {}     # счётчик циклов (для «лёгких» запросов SofaScore/LiveScore)
        self.parts: dict[tuple, dict] = {}        # кэш частей матча у многоэндпоинтных источников
        self.sofa_events: list = []               # последние события Реала в SofaScore
        self.miss: dict[tuple, float] = {}        # (источник, id) → когда не нашли сопоставление
        self.ls_by_date: dict[str, dict] = {}
        # медиа — свои HTTP-клиенты (breaker и счётчики у каждого сайта), в цепочку матча не входят
        self.media = media.make_sources()
        # редкие запросы экрана матча (факты, тур, голоса, трансляция) — свой breaker, в цепочку матча не входят
        self.fx = fotmob.FotMobExtra()
        self.extra_tried: dict[str, float] = {}   # ключ снимка → когда последний раз ходили (удачно или нет)
        self.extra_fail: dict[str, float] = {}    # ключ снимка → не раньше этого времени (эндпоинт не ответил)
        self._extra_task: asyncio.Task | None = None
        self.cycles = {"team": 0, "mapping": 0, "match": 0, "match_failed": 0, "news": 0, "videos": 0,
                       "player": 0, "player_failed": 0, "article": 0, "article_failed": 0}
        self.player_req: deque = deque()          # время запросов карточек игроков (лимит в минуту)
        self.article_req: deque = deque()         # время запросов страниц статей (лимит в минуту)
        self.last_team = 0.0
        self.last_mapping = 0.0
        self.last_news = 0.0
        self.last_videos = 0.0
        self.last_avatars = 0.0
        self.last_cleanup = 0.0
        self._avatar_fetch = None                  # curl_cffi через SOCKS-туннель, создаётся при первой заявке
        self._avatar_close = None
        self._avatar_task: asyncio.Task | None = None
        # прогрев кэша эмблем nginx — фоновой задачей, вне окна матча (app/crests.py)
        self.crests = crests.CrestWarmer()
        self.last_crests = 0.0
        self._crest_task: asyncio.Task | None = None
        # бот: long polling getUpdates — своя asyncio-задача, лайв-такт не ждёт (app/bot.py)
        self.bot = bot.TelegramBot()
        self._bot_task: asyncio.Task | None = None
        # начисление очков прогнозов: раз в SETTLE_INTERVAL и сразу, как увидели новый/исправленный итог
        self.last_settle = 0.0
        self.settle_due = False
        self.predict_clock = utcnow                # подменяется в тестах
        self._predict: PredictionService | None = None
        # перевод для ?lang=en (app/translate.py): заранее — заголовки, анонсы, факты; фоновой задачей
        self.tr = translate.GoogleTranslate()
        self.last_translate = 0.0
        self._translate_task: asyncio.Task | None = None
        # заявки API на матч без снимка — своя задача: человек ждёт, долгий шаг такта её не задерживает
        self._demand_task: asyncio.Task | None = None
        self._demand_failed: dict[str, float] = {}

    async def close(self):
        for t in list(self.adding.values()):
            t.cancel()
        await asyncio.gather(*self.adding.values(), return_exceptions=True)
        for s in (*self.sources.values(), *self.media.values(), self.fx, self.tr, self.bsd, self.meteo):
            await s.close()
        for task in (self._avatar_task, self._bot_task, self._crest_task, self._extra_task, self._translate_task,
                     self._demand_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        if self._avatar_close is not None:
            await self._avatar_close()
        await self.crests.close()
        await self.bot.close()

    # ================= аватары пользователей (заявки API при входе) =================
    async def tick_avatars(self, now: float, limit: int = 2) -> list:
        """Скачать до `limit` аватаров из avatar_queue (predictions.db) через туннель t.me."""
        if now - self.last_avatars < config.AVATAR_INTERVAL:
            return []
        self.last_avatars = now
        try:
            done = await self._avatars_once(limit)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("avatars: ошибка (продолжаю)")
            return []
        for uid, res in done:
            log.info("avatar %s → %s", uid, res)
        self.cycles["avatars"] = self.cycles.get("avatars", 0) + len(done)
        return done

    async def _avatars_once(self, limit: int) -> list:
        conn = predictions_db.connect()
        try:
            if not conn.execute("SELECT 1 FROM avatar_queue LIMIT 1").fetchone():
                return []
            if self._avatar_fetch is None:
                self._avatar_fetch, self._avatar_close = avatars.curl_fetch(config.TG_PROXY, config.SOFA_TIMEOUT)
            done = await avatars.process(conn, self._avatar_fetch, limit=limit,
                                         resolve=self.bot.resolve_file if self.bot.configured() else None)
        finally:
            conn.close()
        return done

    # ================= прогрев эмблем =================

    async def tick_crests(self, now: float) -> dict | None:
        """Раз в минуту: эмблемы команд из таблиц и календаря, которых ещё нет в кэше nginx."""
        if now - self.last_crests < 60:
            return None
        self.last_crests = now
        try:
            res = await self.crests.warm(crests.team_ids(self.conn), now)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("crests: ошибка (продолжаю)")
            return None
        if res["warmed"] or res["failed"]:
            log.info("crests: %s", res)
        return res

    # ================= суточная очистка =================

    def tick_cleanup(self, now: float, force: bool = False) -> dict | None:
        """Раз в CLEANUP_INTERVAL: тексты статей старше 90 дн., аватары тех, кого нет 180 дн.,
        карточки чужих игроков старше 30 дн. (подробности — app/cleanup.py). Не в окне матча."""
        if not force and now - self.last_cleanup < config.CLEANUP_INTERVAL:
            return None
        self.last_cleanup = now
        try:
            pconn = predictions_db.connect()
        except Exception:
            log.exception("cleanup: predictions.db недоступна — аватары пропускаю")
            pconn = None
        try:
            res = cleanup.run(self.conn, pconn, now)
        except Exception:
            log.exception("cleanup: ошибка (продолжаю)")
            return None
        finally:
            if pconn is not None:
                pconn.close()
        log.info("cleanup: %s", res)
        self.cycles["cleanup"] = self.cycles.get("cleanup", 0) + 1
        return res

    # ================= прогнозы: начисление очков =================

    def _predictions(self) -> PredictionService:
        if self._predict is None:
            # матчи — из тех же снимков, что пишет сборщик; прогнозы — DATA_DIR/predictions.db
            self._predict = PredictionService(SnapshotProvider(), clock=self.predict_clock)
        return self._predict

    async def tick_settle(self, now: float, force: bool = False) -> list | None:
        """settle_pending(): матчи, которые начались и ещё не рассчитаны, и исправления итогов за 14 дней.

        Идемпотентно: неизменившийся итог — 'unchanged', очки не удваиваются. Лёгкий проход — раз в 10 мин;
        вне очереди — когда снимок матча впервые стал «завершён» или поменялся итог (счёт, голы).
        """
        if not (force or self.settle_due or now - self.last_settle >= config.SETTLE_INTERVAL):
            return None
        self.last_settle = now
        self.settle_due = False
        try:
            res = await asyncio.to_thread(self._predictions().settle_pending)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("settle: ошибка (продолжаю)")
            return None
        for r in res:
            if r["result"] in ("settled", "resettled", "voided"):
                log.info("settle %s → %s: прогнозов %s, изменено %s", r["match_id"], r["result"],
                         r["predictions"], r["changed"])
        self.cycles["settle"] = self.cycles.get("settle", 0) + 1
        return res

    def _results_sig(self) -> tuple:
        """Итоги сыгранных/идущих матчей календаря — заметить исправление результата после refresh_team."""
        return tuple((f.get("id"), f["status"]["state"], f["home"].get("score"), f["away"].get("score"))
                     for f in self._fixtures() if f["status"].get("finished") or f["status"].get("live"))

    # ================= медиа: новости и видео =================

    def _squad_ids(self) -> set[int] | None:
        """Игроки и тренер из снимка команды — для фильтра новостей. Нет снимка — None (все фамилии)."""
        t = store.get(self.conn, "team")
        if not t:
            return None
        d = t["data"]
        ids = {p["id"] for line in (d.get("squad") or {}).values() for p in line if p.get("id")}
        if (d.get("coach") or {}).get("id"):
            ids.add(d["coach"]["id"])
        return ids or None

    async def refresh_news(self, og_limit: int | None = None, article_limit: int | None = None) -> dict:
        """Ленты RSS → фильтр «про Реал» → без дублей → снимок `news`. Упали все ленты — снимок не трогаем.
        Заодно — тексты статей для свежих новостей (не больше `article_limit`; в окне матча — 0)."""
        self.cycles["news"] += 1
        self.last_news = time.time()
        feeds, fresh, ok_sites = {}, [], []
        squad = self._squad_ids()

        async def pull(f: media.Feed):
            src = self.media[f.site]
            if not src.available():
                return f, None, "disabled" if src.disabled() else "breaker open"
            try:
                return f, media.parse_rss(f, await src.text(f.url, kind=f.key)), None
            except (SourceError, ValueError) as e:
                return f, None, str(e)[:200]

        for f, items, err in await asyncio.gather(*(pull(f) for f in media.NEWS_FEEDS)):
            if items is None:
                feeds[f.key] = {"ok": False, "error": err}
                continue
            matched = [i for i in items if media.is_about_rm(i, squad)]
            feeds[f.key] = {"ok": True, "items": len(items), "matched": len(matched)}
            fresh += matched
            if f.site not in ok_sites:
                ok_sites.append(f.site)
        if not ok_sites:
            log.warning("news: все ленты недоступны: %s", feeds)
            return {"news": "stale", "feeds": feeds}
        prev = store.get(self.conn, "news")
        merged = media.merge_news((prev["data"]["items"] if prev else []), fresh, squad)
        arts = await self._prefetch_articles(
            merged, config.ARTICLE_PER_CYCLE if article_limit is None else article_limit)
        og = await self._news_images(merged, config.NEWS_OG_PER_CYCLE if og_limit is None else og_limit)
        store.put(self.conn, "news", "+".join(ok_sites),
                  {"items": merged, "feeds": feeds, "og_fetched": og, "articles_fetched": arts})
        return {"news": len(merged), "fresh": len(fresh), "og": og, "articles": arts, "feeds": feeds}

    async def _news_images(self, items: list[dict], limit: int) -> int:
        """У Sports.ru в RSS нет картинок: берём og:image со страницы — только для новостей про Реал,
        не больше `limit` за цикл, по одному разу на новость."""
        src = self.media["sportsru_pages"]
        n = 0
        for it in items[:40]:
            if n >= limit or not src.available():
                break
            if it.get("image") or it.get("img_tried") or it.get("site") != "sportsru":
                continue
            n += 1
            it["img_tried"] = True
            try:
                page = await src.text(it["url"], kind="og")
            except SourceError as e:
                log.info("news og: %s: %s", it["url"], e)
                continue
            it["image"] = media.news_image_path(media.og_image(page))
        return n

    # ================= медиа: тексты статей =================
    # Страница источника → article.extract → снимок `article:<aid>`. Кэш навсегда (статьи не меняются).
    # Не вышло — `article_fail:<aid>` с числом попыток: повтор через ARTICLE_RETRY, после
    # ARTICLE_MAX_TRIES — больше не ходим, API показывает лид и ссылку на источник.

    def _article_state(self, aid: str, now: float) -> str:
        """done — статья есть; wait — недавно не вышло или попытки кончились; due — можно идти."""
        if self.conn.execute("SELECT 1 FROM snapshots WHERE key=?", (f"article:{aid}",)).fetchone():
            return "done"
        fail = store.get(self.conn, f"article_fail:{aid}")
        if fail and (fail["data"].get("tries", 0) >= config.ARTICLE_MAX_TRIES
                     or now - fail["fetched_at"] < config.ARTICLE_RETRY):
            return "wait"
        return "due"

    def _article_budget(self, now: float) -> bool:
        while self.article_req and self.article_req[0] < now - 60:
            self.article_req.popleft()
        return len(self.article_req) < config.ARTICLE_RATE_PER_MIN

    def _news_index(self) -> dict[str, dict]:
        """aid → новость из снимка."""
        snap = store.get(self.conn, "news")
        return {media.news_aid(it["id"]): it for it in (snap["data"]["items"] if snap else [])}

    async def refresh_article(self, item: dict) -> dict | None:
        """Скачать и разобрать статью одной новости. None — источник недоступен или текста нет."""
        aid = media.news_aid(item["id"])
        src = self.media.get(media.PAGE_SOURCES.get(item.get("site"), ""))
        if src is None or not src.available():
            return None                       # breaker / выключен — попытку не засчитываем
        self.cycles["article"] += 1
        self.article_req.append(time.time())
        try:
            page = await src.text(item["url"], kind="article")
            a = await asyncio.to_thread(article.extract, item["site"], item["url"], page)
        except (SourceError, article.NoArticle) as e:
            self.cycles["article_failed"] += 1
            prev = store.get(self.conn, f"article_fail:{aid}")
            tries = (prev["data"].get("tries", 0) if prev else 0) + 1
            if isinstance(e, NotFound):
                tries = config.ARTICLE_MAX_TRIES   # страницы нет — повторять незачем
            status = "no_text" if isinstance(e, article.NoArticle) else "fetch"
            store.put(self.conn, f"article_fail:{aid}", src.name,
                      {"tries": tries, "status": status, "error": str(e)[:300], "url": item["url"]})
            log.info("article %s %s: %s (попытка %d)", aid, item["url"], e, tries)
            return None
        data = {**a, "aid": aid, "id": item["id"], "url": item["url"], "site": item["site"],
                "source": item["source"], "title": item.get("title") or a["title"],
                "published": item.get("published") or a["published"],
                "summary": item.get("summary") or "",
                "image": None if a["hero_in_text"] else (a["image"] or item.get("image"))}
        with self.conn:
            store.put(self.conn, f"article:{aid}", src.name, data)
            self.conn.execute("DELETE FROM snapshots WHERE key=?", (f"article_fail:{aid}",))
        return data

    async def _prefetch_articles(self, items: list[dict], limit: int) -> int:
        """Тексты для свежих новостей снимка: не больше `limit` страниц за цикл, новые сначала.
        У Sports.ru из той же страницы берём картинку — og:image отдельно открывать не нужно."""
        n = 0
        now = time.time()
        for it in items[:40]:
            if n >= limit or not self._article_budget(time.time()):
                break
            if self._article_state(media.news_aid(it["id"]), now) != "due":
                continue
            src = self.media.get(media.PAGE_SOURCES.get(it.get("site"), ""))
            if src is None or not src.available():
                continue
            n += 1
            a = await self.refresh_article(it)
            if a and a.get("image") and not it.get("image"):
                it["image"] = a["image"]
                it["img_tried"] = True
        return n

    async def tick_articles(self, now: float, per_tick: int = 2) -> list[str]:
        """Заявки API: человек открыл новость, а текста ещё нет. Лимит в минуту — общий с предзагрузкой."""
        done = []
        index = None
        for aid in store.peek_article_demand(self.conn, 5):
            if len(done) >= per_tick or not self._article_budget(now):
                break
            if not store.drop_article_demand(self.conn, aid):
                continue  # заявку уже забрала другая задача
            if self._article_state(aid, now) != "due":
                continue
            index = index if index is not None else self._news_index()
            item = index.get(aid)
            if not item:
                continue                       # новость ушла из снимка — API ответит 404
            a = await self.refresh_article(item)
            done.append(aid)
            log.info("article demand %s → %s", aid, "ok" if a else "нет текста")
        return done

    async def refresh_videos(self) -> dict:
        """RSS официального канала → снимок `videos` (последние 40). Обзоры матчей собирает API
        из снимков матчей, здесь — только лента канала."""
        self.cycles["videos"] += 1
        self.last_videos = time.time()
        src = self.media["youtube"]
        try:
            fresh = media.parse_youtube(await src.text(media.YT_FEED, kind="channel"))
        except (SourceError, ValueError) as e:
            log.warning("videos: youtube: %s", e)
            return {"videos": "stale", "error": str(e)[:200]}
        if not fresh:
            return {"videos": "stale", "error": "пустая лента"}
        prev = store.get(self.conn, "videos")
        merged = media.merge_videos((prev["data"]["items"] if prev else []), fresh)
        store.put(self.conn, "videos", "youtube", {"items": merged})
        return {"videos": len(merged), "fresh": len(fresh), "shorts": sum(v["short"] for v in fresh)}

    # ================= перевод для ?lang=en =================
    # Заголовки и анонсы свежих новостей, заголовки видео, «Интересные факты» ближайших матчей →
    # таблица translations. Тексты статей переводит API по первому запросу (их много, читают единицы).

    def translate_texts(self, now: float | None = None) -> list[str]:
        """Что нужно перевести заранее и ещё не переведено (новые новости — первыми)."""
        now = time.time() if now is None else now
        texts: list[str | None] = []
        snap = store.get(self.conn, "news")
        for it in (snap["data"]["items"] if snap else [])[:config.TRANSLATE_NEWS_N]:
            texts += [it.get("title"), it.get("summary")]
        vids = store.get(self.conn, "videos")
        texts += [v.get("title") for v in (vids["data"]["items"] if vids else [])]
        for fid in dict.fromkeys([*self.window(now), *self.last_next(now)]):
            ins = store.get(self.conn, f"insights:{fid}")
            if ins:
                d = ins["data"]
                texts.append(d.get("main"))
                texts += [t for team in d.get("teams") or [] for t in team.get("items") or []]
        return translate.missing(self.conn, texts, "en")

    async def tick_translate(self, now: float, force: bool = False) -> dict | None:
        """Раз в TRANSLATE_INTERVAL (и сразу после обновления ленты): до TRANSLATE_PER_TICK запросов,
        не больше TRANSLATE_RATE_PER_MIN в минуту. Google недоступен — breaker, API отдаёт оригинал."""
        if not force and now - self.last_translate < config.TRANSLATE_INTERVAL:
            return None
        self.last_translate = now
        if not self.tr.available():
            return None
        todo = self.translate_texts(now)
        done = reqs = 0
        while (todo and reqs < config.TRANSLATE_PER_TICK
               and self.tr.requests_last_min() < config.TRANSLATE_RATE_PER_MIN):
            batch = [todo[i] for i in translate.groups(todo, translate.CHUNK, config.TRANSLATE_BATCH)[0]]
            reqs += 1
            try:
                out = await self.tr.translate(batch, "en", batch=config.TRANSLATE_BATCH, max_requests=8)
            except SourceError as e:
                log.info("translate: %s", e)
                break
            translate.save(self.conn, dict(zip(batch, out)), "en")
            done += len(batch)
            todo = todo[len(batch):]
        if done or todo:
            log.info("translate: переведено %d, осталось %d", done, len(todo))
        return {"translated": done, "left": len(todo)}

    async def _translate_bg(self, now: float):
        try:
            await self.tick_translate(now)
        except Exception:  # фоновая задача не роняет сборщик
            log.exception("translate: ошибка (продолжаю)")

    # ================= команда / календарь / таблицы =================

    async def refresh_team(self) -> dict:
        """Один запрос FotMob даёт календарь, таблицы и состав. Не вышло — резервы по каждому типу."""
        self.cycles["team"] += 1
        self.last_team = time.time()
        done = {}
        raw = None
        try:
            raw = await self.fm.team()
        except SourceError as e:
            log.warning("team: fotmob: %s", e)
        if raw:
            fixtures = fotmob.normalize_fixtures(raw)
            self._attach_ids(fixtures)
            with self.conn:
                store.put(self.conn, "fixtures", "fotmob", fixtures)
                store.put(self.conn, "tables", "fotmob", fotmob.normalize_tables(raw))
                team = fotmob.normalize_team(raw)
                store.put(self.conn, "team", "fotmob", team)
                store.put(self.conn, "ctx:team", "fotmob", _ctx_from_team(team))
            return {"fixtures": "fotmob", "tables": "fotmob", "team": "fotmob"}

        for kind, fn in (("fixtures", self._fixtures_fallback), ("tables", self._tables_fallback),
                         ("team", self._team_fallback)):
            got = None
            for name, src in (("sofascore", self.ss), ("espn", self.es)):
                if not src.available():
                    continue
                try:
                    data = await fn(name)
                except SourceError as e:
                    log.warning("%s: %s: %s", kind, name, e)
                    continue
                if data:
                    if kind == "team":
                        data = await self._own_team(data)
                    store.put(self.conn, kind, name, data)
                    got = name
                    break
            done[kind] = got or "stale"
        return done

    async def _own_team(self, team: dict) -> dict:
        """Без FotMob: голы, оценки, лидеры и карточки игроков Реала — из наших снимков матчей (app/own_stats.py)."""
        matches = own_stats.load_matches(self.conn)
        names = own_stats.known_names(matches)
        if names != ((store.get(self.conn, "ctx:known") or {}).get("data") or {}):
            store.put(self.conn, "ctx:known", "own", names)
        for line in team["squad"].values():
            for p in line:
                if not p.get("id") and names.get(name_key(p["name"])):
                    p["id"] = names[name_key(p["name"])]
                    p["photo"] = img_player(p["id"])
        if self.bsd.available():
            try:
                tid = await self._bsd_team()
                if tid:
                    team["injuries"] = bsd.normalize_injuries(await self._add("bsd", "team", "squad", 3600,
                                                                              lambda: self.bsd.squad(tid)), self._ctx("bsd"))
            except SourceError as e:
                log.info("team: bsd: %s", e)
        hurt = {str(i["id"]) for i in team["injuries"] if i.get("id")}
        if hurt and "injuries" not in team["available"]:
            team["available"].append("injuries")
        cards = {}
        for line, players in team["squad"].items():
            for p in players:
                if p.get("id"):
                    p["injured"] = str(p["id"]) in hurt
                    cards[int(p["id"])] = (store.get(self.conn, f"player:{p['id']}") or {}).get("data") or {}
        team = own_stats.enrich_team(team, matches, cards)
        now = time.time()
        with self.conn:
            for line, players in team["squad"].items():
                for p in players:
                    if not p.get("id"):
                        continue
                    snap = store.get(self.conn, f"player:{p['id']}")
                    if snap and snap["source"] != "own" and now - snap["fetched_at"] < config.PLAYER_INTERVAL:
                        continue                   # свежая карточка от источника полнее
                    card = own_stats.player_card(matches, int(p["id"]), {**p, "line": line}, snap and snap["data"])
                    if not card:
                        continue
                    inj = next((i for i in team["injuries"] if str(i.get("id")) == str(p["id"])), None)
                    if inj:
                        card["status"] = {"type": inj["type"], "name": None, "expected_return": inj["expected_return"],
                                          "updated": None}
                        card["available"].append("status")
                    store.put(self.conn, f"player:{p['id']}", "own", card)
                    self.conn.execute("DELETE FROM snapshots WHERE key=?", (f"player_fail:{p['id']}",))
        return team

    def _ctx(self, source: str, match_id=None) -> dict:
        ctx = {"teams": store.map_all(self.conn, "team", source),
               "matches": store.map_all(self.conn, "match", source),
               "numbers": {}, "names": {}, "last": {}}
        t = store.get(self.conn, "ctx:team")
        if t:
            ctx["names"].update(t["data"]["names"])
            ctx["last"].update(t["data"]["last"])
        if match_id is not None:
            ctx["match_id"] = int(match_id) if str(match_id).isdigit() else None
            c = store.get(self.conn, f"ctx:match:{match_id}")
            if c:
                ctx["numbers"] = c["data"]["numbers"]
                ctx["names"].update(c["data"]["names"])
                ctx["last"].update(c["data"]["last"])
        for k, v in ((store.get(self.conn, "ctx:known") or {}).get("data") or {}).items():
            ctx["names"].setdefault(k, v)
        return ctx

    async def _sofa_team_events(self) -> list:
        """Последние матчи Реала (страница 0) и все будущие: team/2829/events/next/{page} листаем,
        пока hasNextPage (по 30 матчей на странице; на сезон — 2 страницы, предохранитель — SOFA_NEXT_PAGES).
        Дальние туры (апрель–май) лежат только на второй странице."""
        last = await self.ss.team_events("last")
        evs = list(last.get("events") or [])
        for page in range(SOFA_NEXT_PAGES):
            try:
                nxt = await self.ss.team_events("next", page)
            except NotFound:
                break                         # за последней страницей SofaScore отвечает 404
            evs += nxt.get("events") or []
            if not nxt.get("hasNextPage"):
                break
        self.sofa_events = evs
        return self.sofa_events

    async def _espn_schedules(self, leagues=None) -> dict:
        out = {}
        for lid in leagues or config.LEAGUES:
            slug = config.LEAGUES[lid]["espn"]
            out[slug] = []
            for upcoming in (False, True):
                try:
                    out[slug].append(await self.es.schedule(slug, upcoming))
                except NotFound:
                    pass
        return out

    async def _fixtures_fallback(self, name):
        if name == "sofascore":
            evs = await self._sofa_team_events()
            return sofascore.normalize_fixtures(evs, self._ctx("sofascore"))
        fixtures = espn.normalize_fixtures(await self._espn_schedules(), self._ctx("espn"))
        self._number_fixtures(fixtures)
        return fixtures

    def _number_fixtures(self, fixtures: list) -> None:
        """Матч, которого FotMob нам не давал (новый раунд кубка): без числового id его не видят онлайн, прогнозы
        и напоминания. Даём свой постоянный номер — ESPN_ID_BASE + id ESPN — и запоминаем соответствие."""
        with self.conn:
            for f in fixtures:
                eid = str(f["ids"].get("espn") or "")
                if isinstance(f["id"], int) or not eid.isdigit():
                    continue
                f["id"] = config.ESPN_ID_BASE + int(eid)
                f["ids"]["fotmob"] = f["id"]
                store.map_set(self.conn, "match", "espn", eid, f["id"], f["ids"]["espn_league"])

    async def _tables_fallback(self, name):
        out = []
        if name == "sofascore":
            evs = self.sofa_events or await self._sofa_team_events()
            seasons = {}
            for e in evs:
                ut = ((e.get("tournament") or {}).get("uniqueTournament") or {}).get("id")
                if ut in (8, 7):
                    seasons[ut] = max(seasons.get(ut, 0), (e.get("season") or {}).get("id") or 0)
            for lid in config.TABLE_LEAGUES:
                ut = config.LEAGUES[lid]["sofa"]
                if seasons.get(ut):
                    t = sofascore.normalize_table(await self.ss.standings(ut, seasons[ut]), lid, self._ctx("sofascore"))
                    if t:
                        out.append(t)
        else:
            for lid in config.TABLE_LEAGUES:
                t = espn.normalize_table(await self.es.standings(config.LEAGUES[lid]["espn"]), lid, self._ctx("espn"))
                if t:
                    out.append(t)
        return out

    async def _team_fallback(self, name):
        if name == "sofascore":
            return sofascore.normalize_team(await self.ss.players(), self._ctx("sofascore"))
        return espn.normalize_team(await self.es.roster(), self._ctx("espn"))

    def _attach_ids(self, fixtures: list):
        for f in fixtures:
            fid = f["ids"].get("fotmob")
            if fid:
                for src in ("sofascore", "espn", "livescore"):
                    f["ids"][src] = f["ids"].get(src) or store.from_fotmob(self.conn, "match", src, fid)

    # ================= сопоставление id =================

    async def refresh_mapping(self) -> dict:
        """FotMob-календарь ↔ SofaScore/ESPN по дате и соперникам (+ id команд). Раз в 6 ч."""
        self.cycles["mapping"] += 1
        self.last_mapping = time.time()
        snap = store.get(self.conn, "fixtures")
        fixtures = [f for f in (snap["data"] if snap else []) if isinstance(f.get("id"), int)]
        res = {"fixtures": len(fixtures), "sofascore": 0, "espn": 0}
        if not fixtures:
            return res
        if self.ss.available():
            try:
                evs = await self._sofa_team_events()
                res["sofascore"] = self._map_list(fixtures, "sofascore", [
                    (str(e.get("id")), e.get("startTimestamp"), (e.get("homeTeam") or {}).get("name"),
                     (e.get("awayTeam") or {}).get("name"), (e.get("homeTeam") or {}).get("id"),
                     (e.get("awayTeam") or {}).get("id"), None,
                     config.SOFA_TO_FM_LEAGUE.get(((e.get("tournament") or {}).get("uniqueTournament") or {}).get("id")))
                    for e in evs])
                res["sofascore_events"] = len(evs)
            except SourceError as e:
                log.warning("mapping: sofascore: %s", e)
        if self.es.available():
            try:
                leagues = sorted({f["tournament"]["id"] for f in fixtures} | {87, 42})
                sched = await self._espn_schedules(leagues)
                items = []
                for f in espn.normalize_fixtures(sched):
                    items.append((str(f["ids"]["espn"]), ts(f["kickoff"]), f["home"]["name"], f["away"]["name"],
                                  f["_espn_team_ids"][0], f["_espn_team_ids"][1], f["ids"]["espn_league"],
                                  config.ESPN_TO_FM_LEAGUE.get(f["ids"]["espn_league"])))
                res["espn"] = self._map_list(fixtures, "espn", items)
            except SourceError as e:
                log.warning("mapping: espn: %s", e)
        if self.ss.available():
            try:
                res["players"] = self._map_squad_players(await self.ss.players())
            except SourceError as e:
                log.warning("mapping: sofascore players: %s", e)
        self._attach_ids(snap["data"])  # те же объекты, что и fixtures
        store.put(self.conn, "fixtures", snap["source"], snap["data"], fetched_at=snap["fetched_at"])
        return res

    def _map_squad_players(self, raw: dict) -> int:
        """Игроки Реала: SofaScore team/2829/players ↔ состав FotMob по имени; если у обоих есть дата
        рождения — она обязана совпасть. Неоднозначно (два кандидата) — не сопоставляем."""
        t = store.get(self.conn, "team")
        squad = [p for line in ((t or {}).get("data", {}).get("squad") or {}).values() for p in line if p.get("id")]
        n = 0
        with self.conn:
            for it in raw.get("players") or []:
                sp = it.get("player") or {}
                birth = iso_utc_date(sp.get("dateOfBirthTimestamp"))
                cands = [p for p in squad if same_person(p.get("name"), sp.get("name"))
                         and (not birth or not p.get("birth") or p["birth"][:10] == birth)]
                if len(cands) == 1 and sp.get("id"):
                    store.map_set(self.conn, "player", "sofascore", sp["id"], cands[0]["id"], "squad")
                    n += 1
        return n

    def _map_list(self, fixtures, source, items) -> int:
        """items: (id, начало unix, хозяева, гости, id хозяев, id гостей, note[, турнир FotMob]).
        Турнир (если источник его дал) обязан совпасть: иначе в запасном правиле ±4 дня матч Ла Лиги
        с Реал Сосьедадом 7 февраля уходил в Суперкубок с той же парой 3 февраля."""
        n = 0
        teams = store.map_all(self.conn, "team", source)

        def team_ok(fside: dict, name, sid_team) -> bool:
            # имя или уже известный id команды у источника («Real Racing Club» = «Racing Santander»)
            return same_team(fside["name"], name) or (
                sid_team is not None and teams.get(str(sid_team)) == str(fside.get("id")))

        def league_ok(f: dict, league) -> bool:
            return league is None or (f.get("tournament") or {}).get("id") in (None, league)

        with self.conn:
            for sid, start, hname, aname, hid, aid, note, *rest in items:
                league = rest[0] if rest else None
                if not start:
                    continue
                near = [f for f in fixtures
                        if ts(f["kickoff"]) is not None and abs(ts(f["kickoff"]) - float(start)) <= 3 * 3600]
                for f in near:
                    names_ok = team_ok(f["home"], hname, hid) and team_ok(f["away"], aname, aid)
                    # Реал не играет два матча за 3 часа: единственный кандидат с Реалом на той же
                    # стороне — тот же матч, даже если имена соперника не совпали
                    # («Racing Santander» / «Real Racing Club»)
                    real_side_ok = len(near) == 1 and (
                        (f["home"]["id"] == config.TEAM_ID and same_team(hname, "Real Madrid")) or
                        (f["away"]["id"] == config.TEAM_ID and same_team(aname, "Real Madrid")))
                    if (names_ok or real_side_ok) and league_ok(f, league):
                        break
                else:
                    # дальние туры без назначенного времени: у источников разные даты-заглушки.
                    # Пара «хозяин–гость» в одном турнире за ±4 дня не повторяется — сопоставляем по ней,
                    # из нескольких кандидатов — ближайший по времени.
                    cands = [f for f in fixtures if ts(f["kickoff"]) is not None
                             and abs(ts(f["kickoff"]) - float(start)) <= 4 * 86400 and league_ok(f, league)
                             and team_ok(f["home"], hname, hid) and team_ok(f["away"], aname, aid)]
                    if not cands:
                        continue
                    f = min(cands, key=lambda f: abs(ts(f["kickoff"]) - float(start)))
                store.map_set(self.conn, "match", source, sid, f["id"], note)
                store.map_set(self.conn, "team", source, hid, f["home"]["id"])
                store.map_set(self.conn, "team", source, aid, f["away"]["id"])
                for t_sid, t_fid in ((hid, f["home"]["id"]), (aid, f["away"]["id"])):
                    if t_sid not in (None, "") and t_fid not in (None, ""):
                        teams[str(t_sid)] = str(t_fid)
                n += 1
        return n

    async def _match_info(self, fid) -> dict | None:
        """Дата и соперники матча — для поиска id в резервных источниках."""
        for key in (f"match:{fid}", "fixtures"):
            s = store.get(self.conn, key)
            if not s:
                continue
            items = [s["data"]] if key.startswith("match:") else s["data"]
            for f in items:
                if str(f.get("id")) == str(fid) or str((f.get("ids") or {}).get("fotmob")) == str(fid):
                    return {"kickoff": f.get("kickoff"), "home": f["home"]["name"], "away": f["away"]["name"],
                            "home_id": f["home"].get("id"), "away_id": f["away"].get("id"),
                            "league": (f.get("tournament") or {}).get("id")}
        return None

    def _missed(self, source: str, fid) -> bool:
        """Недавно не нашли id — не тратим запросы на повторный поиск 10 минут."""
        return time.time() - self.miss.get((source, str(fid)), 0) < 600

    async def _sofa_id(self, fid) -> str | None:
        sid = store.from_fotmob(self.conn, "match", "sofascore", fid)
        if sid or self._missed("sofascore", fid):
            return sid
        info = await self._match_info(fid)
        if not info or not info["kickoff"]:
            return None
        self.miss[("sofascore", str(fid))] = time.time()
        # сначала события Реала (дёшево); для чужого идущего матча — общий список лайва
        # (scheduled-events/{дата} у SofaScore больше нет: 404)
        cand = self.sofa_events or (await self._sofa_team_events())
        if not any(_sofa_match(e, info) for e in cand) and abs(time.time() - (ts(info["kickoff"]) or 0)) < 4 * 3600:
            cand = (await self.ss.live_events()).get("events") or []
        for e in cand:
            if _sofa_match(e, info):
                with self.conn:
                    store.map_set(self.conn, "match", "sofascore", e["id"], fid, "auto")
                    store.map_set(self.conn, "team", "sofascore", (e.get("homeTeam") or {}).get("id"), info["home_id"])
                    store.map_set(self.conn, "team", "sofascore", (e.get("awayTeam") or {}).get("id"), info["away_id"])
                self.miss.pop(("sofascore", str(fid)), None)
                return str(e["id"])
        return None

    async def _ls_id(self, fid) -> str | None:
        eid = store.from_fotmob(self.conn, "match", "livescore", fid)
        if eid or self._missed("livescore", fid):
            return eid
        info = await self._match_info(fid)
        if not info or not info["kickoff"]:
            return None
        self.miss[("livescore", str(fid))] = time.time()
        day = _ymd(info["kickoff"])
        if day not in self.ls_by_date:
            self.ls_by_date[day] = await self.ls.by_date(day)
        eid, exact = livescore.find_event(self.ls_by_date[day], info["home"], info["away"], info["kickoff"])
        if not eid:
            return None
        sb = await self.ls.part("scoreboard", eid)
        ids = livescore.fotmob_ids(sb)
        if ids["match"] and str(ids["match"]) != str(fid):
            # у части лиг FotMob сменил id (1000xxxxxx), а LiveScore помнит старый —
            # тогда верим точному совпадению обеих команд и времени начала
            if not exact:
                log.warning("livescore: Eid %s указывает на FotMob %s, а не %s — не сопоставляю",
                            eid, ids["match"], fid)
                return None
            log.info("livescore: Eid %s: в Pids FotMob %s (≠ %s), но команды и время совпали", eid, ids["match"], fid)
            note = "date+teams (pids differ)"
        else:
            note = "pids" if ids["match"] else "date+teams"
        with self.conn:
            store.map_set(self.conn, "match", "livescore", eid, fid, note)
            if note == "pids":
                for side in ("home", "away"):
                    if ids[side] and ids[f"sofa_{side}"]:
                        store.map_set(self.conn, "team", "sofascore", ids[f"sofa_{side}"], ids[side], "livescore-pids")
        self.parts[("livescore", fid, "scoreboard")] = sb
        self.miss.pop(("livescore", str(fid)), None)
        return str(eid)

    # ================= игроки =================

    def _squad_player_ids(self) -> list[str]:
        t = store.get(self.conn, "team")
        if not t:
            return []
        return [str(p["id"]) for line in (t["data"].get("squad") or {}).values() for p in line if p.get("id")]

    def player_ttl(self, pid, data: dict | None) -> int:
        """Свои — раз в 6 ч (обновляются заранее), чужие — кэш 24 ч."""
        own = str(pid) in self._squad_player_ids() or ((data or {}).get("team") or {}).get("id") == config.TEAM_ID
        return config.PLAYER_INTERVAL if own else config.PLAYER_FOREIGN_TTL

    def _player_budget(self, now: float, cost: int = 1) -> bool:
        """Не больше PLAYER_RATE_PER_MIN запросов карточек в минуту (FotMob и SofaScore вместе)."""
        while self.player_req and self.player_req[0] < now - 60:
            self.player_req.popleft()
        return len(self.player_req) + cost <= config.PLAYER_RATE_PER_MIN

    def _spend(self, n: int = 1):
        now = time.time()
        self.player_req.extend([now] * n)

    async def refresh_player(self, pid) -> dict | None:
        """FotMob → SofaScore (если знаем id игрока у SofaScore). Не вышло — снимок не трогаем,
        пишем `player_fail:<id>`, чтобы API ответил честной ошибкой вместо вечного «загружаем»."""
        pid = str(pid)
        self.cycles["player"] += 1
        errors, not_found = {}, False
        for name in ("fotmob", "sofascore"):
            src = self.sources[name]
            if not src.available():
                errors[name] = "disabled" if src.disabled() else "breaker open"
                continue
            try:
                p = await getattr(self, f"_player_{name}")(pid)
            except NotFound as e:
                errors[name] = f"not found: {e}"[:200]
                if name == "fotmob":
                    not_found = True
                    break  # у FotMob нет такого id — резерв искать нечего
                continue
            except SourceError as e:
                errors[name] = str(e)[:200]
                continue
            except Exception as e:  # ошибка нормализатора не роняет такт
                log.exception("player %s: %s: нормализатор упал", pid, name)
                errors[name] = f"normalize: {type(e).__name__}: {e}"[:200]
                continue
            if not p:
                errors[name] = "no id mapping"
                continue
            p["fallback_errors"] = errors or None
            self._merge_team_status(pid, p)
            with self.conn:
                store.put(self.conn, f"player:{pid}", name, p)
                self.conn.execute("DELETE FROM snapshots WHERE key=?", (f"player_fail:{pid}",))
            return p
        self.cycles["player_failed"] += 1
        store.put(self.conn, f"player_fail:{pid}", "collector", {"errors": errors, "not_found": not_found})
        log.warning("player %s: нет данных: %s", pid, errors)
        return None

    async def _player_fotmob(self, pid):
        self._spend(1)
        return fotmob.normalize_player(await self.fm.player(pid))

    async def _player_sofascore(self, pid):
        sid = store.from_fotmob(self.conn, "player", "sofascore", pid)
        if not sid:
            return None
        self._spend(2)
        raw = await self.ss.player(sid)
        try:
            last = await self.ss.player_events(sid)
        except NotFound:
            last = None
        ctx = {"fotmob_id": int(pid), "teams": store.map_all(self.conn, "team", "sofascore"),
               "matches": store.map_all(self.conn, "match", "sofascore")}
        return sofascore.normalize_player(raw, last, ctx)

    def _merge_team_status(self, pid: str, p: dict):
        """У FotMob в playerData нет дисквалификаций — берём статус из лазарета снимка команды."""
        if p.get("status"):
            return
        t = store.get(self.conn, "team")
        inj = next((i for i in ((t or {}).get("data", {}).get("injuries") or []) if str(i.get("id")) == pid), None)
        if inj:
            p["status"] = {"type": inj.get("type") or "injury", "name": None,
                           "expected_return": inj.get("expected_return"), "updated": None}
            if "status" not in p["available"]:
                p["available"].append("status")

    def _recent_fail(self, pid: str, now: float) -> bool:
        """Отказ — по записи player_fail в базе (её же читает API), а не по памяти процесса:
        иначе после ручной чистки или перезапуска API и сборщик разошлись бы."""
        row = self.conn.execute("SELECT fetched_at FROM snapshots WHERE key=?", (f"player_fail:{pid}",)).fetchone()
        return bool(row) and now - row[0] < config.PLAYER_FAIL_RETRY

    def players_due(self, now: float) -> list[str]:
        """Игроки состава, у которых снимок старше 6 ч (или его нет), кроме недавно не давшихся."""
        out = []
        for pid in self._squad_player_ids():
            if self._recent_fail(pid, now):
                continue
            row = self.conn.execute("SELECT fetched_at, source FROM snapshots WHERE key=?", (f"player:{pid}",)).fetchone()
            # карточка, посчитанная нами, свежая всегда; FotMob вернулся — пора заменить её полной
            own = bool(row) and row[1] == "own"
            if not row or (self.fm.available() if own else now - row[0] >= config.PLAYER_INTERVAL):
                out.append(pid)
        return out

    async def tick_players(self, now: float, squad: bool = True, per_tick: int = 2) -> list[str]:
        """Один такт: сначала заявки API (человек ждёт), потом плановое обновление состава.
        Лимит в минуту общий; за такт — не больше per_tick игроков, чтобы не задерживать лайв."""
        done = []
        for pid in store.peek_player_demand(self.conn, 10):
            if len(done) >= per_tick or not self._player_budget(now):
                return done
            if not store.drop_player_demand(self.conn, pid):
                continue  # заявку уже забрала другая задача (такт и _demand_loop смотрят одну очередь)
            snap = store.get(self.conn, f"player:{pid}")
            if snap and now - snap["fetched_at"] < self.player_ttl(pid, snap["data"]):
                continue  # уже свежий (успели подтянуть по другой заявке)
            if self._recent_fail(pid, now):
                continue  # недавно не вышло — API уже отдаёт ошибку из player_fail
            p = await self.refresh_player(pid)
            done.append(pid)
            log.info("player demand %s → %s", pid, p and p["source"])
        if squad:
            for pid in self.players_due(now):
                if len(done) >= per_tick or not self._player_budget(now):
                    break
                p = await self.refresh_player(pid)
                done.append(pid)
                log.info("player %s → %s", pid, p and p["source"])
        return done

    # ================= матч =================

    async def refresh_match(self, fid, live: bool = False) -> dict | None:
        """Цепочка источников для одного матча. Возвращает снимок или None (все упали)."""
        fid = str(fid)
        self.cycles["match"] += 1
        n = self.match_cycle[fid] = self.match_cycle.get(fid, 0) + 1
        full = (not live) or n % 3 == 1   # в лайве тяжёлые части у резервов — раз в 3 цикла
        prev = store.get(self.conn, f"match:{fid}")
        errors = {}
        for name in config.SOURCE_ORDER:
            src = self.sources[name]
            if not src.available():
                errors[name] = "disabled" if src.disabled() else "breaker open"
                continue
            try:
                m = await getattr(self, f"_match_{name}")(fid, full)
            except SourceError as e:
                errors[name] = str(e)[:200]
                continue
            except Exception as e:  # ошибка нормализатора не должна ронять цикл
                log.exception("match %s: %s: нормализатор упал", fid, name)
                errors[name] = f"normalize: {type(e).__name__}: {e}"[:200]
                continue
            if not m:
                errors[name] = "no id mapping"
                continue
            m["fetched_from"] = name
            for other in ("sofascore", "espn", "livescore"):
                m["ids"][other] = m["ids"].get(other) or store.from_fotmob(self.conn, "match", other, fid)
            m["fallback_errors"] = errors or None
            if name == "fotmob":
                await self._fill_goals(fid, m)
            now = time.time()
            if name != "fotmob" and not (keep_fuller(prev, m, now) and prev["source"] == "fotmob"):
                await self._enrich(fid, m)
                if prev and m["status"]["finished"] and _score_state(prev["data"]) == _score_state(m):
                    blend.fill(m, prev["data"], prev["source"])   # что добыли раньше — не теряем
            if keep_fuller(prev, m, now):
                # завершённый матч, счёт и статус те же, а старый снимок полнее — его и оставляем
                log.info("match %s: %s беднее снимка %s (%d < %d пунктов) — оставляю прежний", fid, name,
                         prev["source"], len(m.get("available") or []), len(prev["data"].get("available") or []))
                return prev["data"]
            borrow_live_blocks(prev, m, now)
            borrow_static_blocks(prev, m, now)
            # новый или исправленный итог — очки прогнозов пересчитать в этом же такте
            if m["status"]["finished"] and _result_of(m) != _result_of((prev or {}).get("data")):
                self.settle_due = True
            # момент, когда впервые увидели «завершён» — для окна +30 мин
            seen = (prev or {}).get("data", {}).get("finished_seen_at") if prev else None
            m["finished_seen_at"] = seen or (time.time() if m["status"]["finished"] else None)
            if not m["status"]["finished"]:
                m["finished_seen_at"] = None
            store.put(self.conn, f"match:{fid}", name, m)
            return m
        self.cycles["match_failed"] += 1
        log.warning("match %s: все источники недоступны: %s", fid, errors)
        return None

    async def _fill_goals(self, fid, m) -> None:
        """FotMob бывает отдаёт счёт, а событий голов нет (Реал — Лейпциг 21.10: 1:0, в events только перерыв).
        Тогда голы — у резерва с тем же счётом и полным числом голов; остальные события остаются от FotMob."""
        hs, as_ = m["home"].get("score"), m["away"].get("score")
        if hs is None or as_ is None or m["status"]["state"] == "scheduled":
            return
        mine = [e for e in m["events"] if e["type"] == "goal" and not e.get("shootout")]
        if len(mine) >= hs + as_:
            return
        for name in ("espn", "sofascore"):
            if not self.sources[name].available():
                continue
            try:
                o = await getattr(self, f"_match_{name}")(fid, False)
            except Exception as e:  # noqa: BLE001 — резерв для голов, не повод ронять снимок FotMob
                log.info("match %s: голы у %s не взял: %s", fid, name, str(e)[:120])
                continue
            if not o or (o["home"].get("score"), o["away"].get("score")) != (hs, as_):
                continue
            goals = [e for e in o["events"] if e["type"] == "goal" and not e.get("shootout")]
            if len(goals) != hs + as_:
                continue
            rest = [e for e in m["events"] if not (e["type"] == "goal" and not e.get("shootout"))]
            m["events"] = sorted(rest + goals, key=lambda e: (e.get("minute") or 0, e.get("added") or 0))
            m["goals_from"] = name
            log.info("match %s: голы FotMob %d < счёта %d:%d — взял у %s", fid, len(mine), hs, as_, name)
            return

    async def _match_fotmob(self, fid, full):
        raw = await self.fm.match(fid)
        m = fotmob.normalize_match(raw)
        if m.get("lineups"):
            store.put(self.conn, f"ctx:match:{fid}", "fotmob", _ctx_from_match(m))
        # адреса редких запросов (факты, тур, трансляция) — из того же ответа; для tick_extras и API
        meta = fotmob.match_meta(raw)
        old = store.get(self.conn, f"ctx:fm:{fid}")
        if not old or old["data"] != meta:
            store.put(self.conn, f"ctx:fm:{fid}", "fotmob", meta)
        return m

    async def _match_sofascore(self, fid, full):
        sid = await self._sofa_id(fid)
        if not sid:
            return None
        key = ("sofascore", fid)
        b = self.parts.setdefault(key, {})
        b["event"] = await self.ss.event(sid)
        st = ((b["event"].get("event") or {}).get("status") or {}).get("type")
        if st != "notstarted" or full:
            b["incidents"] = await self.ss.part(sid, "incidents")
        if full or "lineups" not in b:
            for part in ("lineups", "statistics", "shotmap", "graph"):
                if st == "notstarted" and part != "lineups":
                    continue
                b[part] = await self.ss.part(sid, part)
        if st == "finished" and (full or "best" not in b):
            b["best"] = await self.ss.part(sid, "best-players/summary")
        m = sofascore.normalize_match(b, self._ctx("sofascore", fid))
        # заодно запоминаем id игроков обеих команд: SofaScore ↔ FotMob (по номеру и стороне из составов
        # FotMob этого же матча) — это резерв для карточек чужих игроков
        with self.conn:
            for side in ("home", "away"):
                lu = (m.get("lineups") or {}).get(side) or {}
                for p in (lu.get("starters") or []) + (lu.get("subs") or []):
                    if p.get("id") and p.get("source_id"):
                        store.map_set(self.conn, "player", "sofascore", p["source_id"], p["id"], "lineup")
        return m

    async def _match_espn(self, fid, full):
        eid = store.from_fotmob(self.conn, "match", "espn", fid)
        if not eid:
            return None
        row = self.conn.execute("SELECT note FROM idmap WHERE kind='match' AND source='espn' AND source_id=?",
                                (eid,)).fetchone()
        slug = row[0] if row and row[0] else None
        if not slug:
            info = await self._match_info(fid)
            slug = config.LEAGUES.get((info or {}).get("league"), {}).get("espn")
        if not slug:
            return None
        raw, ctx = await self.es.summary(slug, eid), self._ctx("espn", fid)
        old = store.get(self.conn, f"ltc:{fid}")
        if not old or old["source"] == "espn":     # ленту от FotMob у старых матчей не трогаем
            feed = espn.normalize_commentary(raw, ctx)
            if feed:
                store.put(self.conn, f"ltc:{fid}", "espn", feed)
        return espn.normalize_match(raw, ctx)

    # ================= добавки к матчу: BSD и погода =================

    async def _add(self, source: str, fid: str, part: str, ttl: float, fetch):
        """Часть добавки с кэшем в памяти, не чаще раза в ttl. Прежние данные есть — отдаём их сразу, новые
        качаются в фоне и попадут в следующий круг: BSD бывает отвечает 5 с, счёт этого ждать не должен.
        Прежних нет — ждём; оборвал ENRICH_TIMEOUT — загрузка всё равно дойдёт до кэша."""
        key = (source, str(fid), part)
        hit = self.adds.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        task = self.adding.get(key)
        if not task:
            task = self.adding[key] = asyncio.create_task(self._add_fetch(key, fetch))
        return hit[1] if hit else await asyncio.shield(task)

    async def _add_fetch(self, key: tuple, fetch):
        try:
            data = await fetch()
            if len(self.adds) > 300:
                for k in sorted(self.adds, key=lambda k: self.adds[k][0])[:100]:
                    del self.adds[k]
            self.adds[key] = (time.time(), data)
            return data
        except SourceError:
            if key in self.adds:               # следующая попытка — через ttl, а не на каждом круге
                self.adds[key] = (time.time(), self.adds[key][1])
                return self.adds[key][1]
            raise
        finally:
            self.adding.pop(key, None)

    async def _enrich(self, fid: str, m: dict) -> None:
        """Счёт и события ждать не заставляем: в лайве на все добавки вместе — не больше ENRICH_TIMEOUT."""
        limit = config.ENRICH_TIMEOUT * (1 if m["status"]["live"] else 4)

        async def safe(name, coro):
            try:
                return name, await asyncio.wait_for(coro, limit)
            except (SourceError, asyncio.TimeoutError) as e:
                log.info("match %s: добавка %s: %s", fid, name, str(e)[:120] or type(e).__name__)
            except Exception:
                log.exception("match %s: добавка %s: ошибка (матч не трогаю)", fid, name)
            return name, None

        jobs = []
        if self.bsd.available():
            jobs.append(safe("bsd", self._bsd_blocks(fid, m)))
        if self.meteo.available() and not m.get("weather") and weather.due(m.get("kickoff")):
            jobs.append(safe("openmeteo", self._weather(fid, m)))
        for name, got in await asyncio.gather(*jobs):
            if name == "bsd":
                blend.fill(m, got, "bsd")
            elif got:
                m["weather"] = got
                m["mixed"] = {**(m.get("mixed") or {}), "weather": name}
                m["available"] = compute_available(m)

    async def _weather(self, fid: str, m: dict) -> dict | None:
        v = m.get("venue") or {}
        if not v.get("city"):
            return None
        city = v["city"].split(",")[0].strip()
        country = v["country"].get("name") if isinstance(v.get("country"), dict) else v.get("country")
        spot = await self._add("openmeteo", city, "place", 30 * 86400, lambda: self.meteo.place(city))
        at = weather.pick_place(spot, country)
        if not at:
            return None
        raw = await self._add("openmeteo", fid, "hourly", 3600, lambda: self.meteo.hourly(*at, m["kickoff"][:10]))
        return weather.normalize(raw, m["kickoff"])

    async def _bsd_team(self) -> str | None:
        tid = store.from_fotmob(self.conn, "team", "bsd", config.TEAM_ID)
        if not tid:
            tid = bsd.pick_team(await self._add("bsd", "team", "search", 3600, lambda: self.bsd.teams("Real Madrid")))
            if tid:
                store.map_set(self.conn, "team", "bsd", tid, config.TEAM_ID)
        return tid

    async def _bsd_blocks(self, fid: str, m: dict) -> dict | None:
        eid = store.from_fotmob(self.conn, "match", "bsd", fid)
        if not eid:
            tid = await self._bsd_team()
            if not tid or not m.get("kickoff"):
                return None
            raw = await self._add("bsd", fid, "find", 1800, lambda: self.bsd.events(tid, *bsd.day_range(m["kickoff"])))
            e = bsd.find_event(raw, tid, m["home"]["name"], m["away"]["name"], str(m["home"]["id"]) == str(config.TEAM_ID),
                               m["kickoff"])
            if not e:
                return None
            eid = e["id"]
            store.map_set(self.conn, "match", "bsd", eid, fid, "date+teams")
        st = m["status"]
        # лимит — 7500 в сутки: в лайве около 5 запросов в минуту, вне матча — по одному кругу в полчаса
        live, slow = (config.BSD_LIVE_INTERVAL, 300) if st["live"] else (120, 900)
        want = {"event": (slow, lambda: self.bsd.event(eid)), "lineups": (slow, lambda: self.bsd.part(eid, "lineups")),
                "h2h": (86400, lambda: self.bsd.part(eid, "h2h"))}
        if st["live"] or st["finished"]:
            want["stats"] = (live, lambda: self.bsd.part(eid, "stats"))
            want["player-stats"] = (live, lambda: self.bsd.part(eid, "player-stats"))
        got = await asyncio.gather(*(self._add("bsd", fid, k, ttl, fn) for k, (ttl, fn) in want.items()),
                                   return_exceptions=True)
        b = {k: v for k, v in zip(want, got) if isinstance(v, dict)}
        if not b:
            raise next(e for e in got if isinstance(e, Exception))
        rid = (b.get("event") or {}).get("referee_id")
        if rid:
            try:
                b["referee"] = await self._add("bsd", f"ref{rid}", "referee", 86400, lambda: self.bsd.referee(rid))
            except SourceError as e:
                log.info("match %s: bsd: судья: %s", fid, e)
        return bsd.normalize_match(b, self._ctx("bsd", fid))

    async def _match_livescore(self, fid, full):
        eid = await self._ls_id(fid)
        if not eid:
            return None
        b = {}
        for part in ("scoreboard", "incidents", "lineups", "statistics"):
            k = ("livescore", fid, part)
            if part in ("scoreboard", "incidents") or full or k not in self.parts:
                try:
                    self.parts[k] = await self.ls.part(part, eid)
                except NotFound:
                    self.parts[k] = {}
            b[part] = self.parts[k]
        return livescore.normalize_match(b, self._ctx("livescore", fid))

    # ================= экран матча: факты, тур, голоса, трансляция =================
    # Редкие запросы FotMob (клиент fotmob_extra). Каждый пишет свой снимок; не вышло — снимок не трогаем,
    # повтор не раньше EXTRA_FAIL_BACKOFF. Частоты — config (INSIGHTS_*, ROUND_*, VOTE_*, LTC_*).

    def _extra_last(self, key: str) -> float:
        """Когда последний раз ходили за этим снимком: удачный снимок в базе или попытка в памяти."""
        row = self.conn.execute("SELECT fetched_at FROM snapshots WHERE key=?", (key,)).fetchone()
        return max(row[0] if row else 0.0, self.extra_tried.get(key, 0.0))

    def _final_due(self, key: str, fin_seen: float | None, now: float) -> bool:
        """После «завершён» — один финальный снимок (через EXTRA_FINAL_DELAY), дальше заморозка."""
        if not fin_seen:
            return False
        at = fin_seen + config.EXTRA_FINAL_DELAY
        return now >= at and self._extra_last(key) < at

    def round_interval(self, snap: dict | None, now: float) -> int | None:
        """Тур идёт (есть live) или до ближайшего несыгранного матча меньше часа — раз в минуту;
        все матчи сыграны — больше не ходим (None); иначе — раз в ROUND_IDLE_INTERVAL."""
        if not snap:
            return 0
        rows = snap["data"].get("matches") or []
        if any(r["status"]["live"] for r in rows):
            return config.ROUND_LIVE_INTERVAL
        todo = [r for r in rows if not r["status"]["finished"]
                and r["status"]["state"] not in ("postponed", "cancelled", "abandoned")]
        if not todo:
            return None
        for r in todo:
            ko = ts(r.get("kickoff"))
            # началось по расписанию, а статус ещё «до начала» — тоже считаем идущим (до 3 ч)
            if ko is not None and ko - config.ROUND_BEFORE <= now <= ko + 3 * 3600:
                return config.ROUND_LIVE_INTERVAL
        return config.ROUND_IDLE_INTERVAL

    def extras_plan(self, now: float, win: list[str] | None = None) -> list[tuple[str, str, str]]:
        """Что пора скачать: [(вид, id матча, ключ снимка)]. Только матчи Реала: в окне, ближайший и
        последний сыгранный (у него — только тур, пока тур не доигран)."""
        win = self.window(now) if win is None else win
        ln = self.last_next(now)
        upcoming = [f for f in ln if f not in win and not self._is_finished(f)]
        last = [f for f in ln if f not in win and self._is_finished(f)]
        plan, seen = [], set()

        def add(kind, fid, key, interval, final=False, fin_seen=None):
            if key in seen or (interval is None and not final) or self.fx.feature_disabled(kind):
                return
            if now < self.extra_fail.get(key, 0):
                return
            if final:
                if not self._final_due(key, fin_seen, now):
                    return
            elif now - self._extra_last(key) < interval:
                return
            seen.add(key)
            plan.append((kind, fid, key))

        for fid in dict.fromkeys([*win, *upcoming, *last]):
            meta = store.get(self.conn, f"ctx:fm:{fid}")
            snap = store.get(self.conn, f"match:{fid}")
            if not meta or not snap:
                continue                           # без matchDetails FotMob адресов запросов не знаем
            meta, m = meta["data"], snap["data"]
            st = m["status"]
            ko = ts(m.get("kickoff"))
            fin_seen = m.get("finished_seen_at")
            in_win = fid in win
            ahead = ko - now if ko is not None else None
            # тур — Ла Лига и ЛЧ; для сыгранного матча — пока тур не доигран
            rk = meta.get("round_key")
            if rk and meta.get("parent_league_id") in config.ROUND_LEAGUES:
                add("round", fid, rk, self.round_interval(store.get(self.conn, rk), now))
            if fid in last:
                continue
            # интересные факты: до матча и в лайве; после свистка не нужны
            if meta.get("insights_url") and not st["finished"] and (in_win or (ahead is not None and ahead <= config.INSIGHTS_AHEAD)):
                add("insights", fid, f"insights:{fid}", config.INSIGHTS_LIVE_INTERVAL if in_win else config.INSIGHTS_INTERVAL)
            # голоса: до матча раз в 10 мин, в лайве — 5, после свистка — один финальный снимок
            if st["finished"]:
                add("vote", fid, f"vote:{fid}", 0, final=True, fin_seen=fin_seen)
            elif st["live"]:
                add("vote", fid, f"vote:{fid}", config.VOTE_LIVE_INTERVAL)
            elif ahead is not None and ahead <= config.VOTE_AHEAD:
                add("vote", fid, f"vote:{fid}", config.VOTE_INTERVAL)
            # трансляция: только в окне матча, в лайве — раз в LTC_INTERVAL
            if in_win and "en" in (meta.get("ltc_langs") or []):
                if st["finished"]:
                    add("ltc", fid, f"ltc:{fid}", 0, final=True, fin_seen=fin_seen)
                elif st["live"]:
                    add("ltc", fid, f"ltc:{fid}", config.LTC_INTERVAL)
                else:
                    add("ltc", fid, f"ltc:{fid}", config.LTC_PRE_INTERVAL)
        return plan

    def _is_finished(self, fid: str) -> bool:
        s = store.get(self.conn, f"match:{fid}")
        if s:
            return bool(s["data"]["status"]["finished"])
        f = next((f for f in self._fixtures() if str(f.get("id")) == str(fid)), None)
        return bool(f and f["status"]["finished"])

    async def refresh_extra(self, kind: str, fid: str, key: str, now: float | None = None) -> bool | None:
        """Один запрос. True — снимок записан, False — у FotMob пока нет данных (404 / пусто), None — ошибка."""
        now = time.time() if now is None else now
        self.extra_tried[key] = now
        meta = (store.get(self.conn, f"ctx:fm:{fid}") or {}).get("data") or {}
        try:
            if kind == "insights":
                data = fotmob.normalize_insights(
                    await self.fx.insights(fid, meta["insights_url"], meta.get("insights_languages")),
                    meta.get("home_id"), meta.get("away_id"))
            elif kind == "round":
                data = fotmob.normalize_round(await self.fx.round(fid, meta.get("league_id")),
                                              meta.get("parent_league_id"))
            elif kind == "vote":
                data = fotmob.normalize_vote(await self.fx.vote(fid))
            elif kind == "ltc":
                data = fotmob.normalize_ltc(await self.fx.ltc(fid, meta.get("ltc_teams") or []))
            else:
                return None
        except NotFound:
            self._empty_backoff(kind, fid, key, now)
            return False
        except SourceError as e:
            self.extra_fail[key] = now + config.EXTRA_FAIL_BACKOFF
            log.info("extra %s %s: %s", kind, fid, e)
            return None
        except Exception:  # нормализатор не роняет такт
            self.extra_fail[key] = now + config.EXTRA_FAIL_BACKOFF
            log.exception("extra %s %s: нормализатор упал", kind, fid)
            return None
        self.extra_fail.pop(key, None)
        if not data:
            self._empty_backoff(kind, fid, key, now)
            return False
        if kind == "round":
            data["match_ids"] = [r["id"] for r in data["matches"] if r.get("id")]
        store.put(self.conn, key, "fotmob", data, fetched_at=now)
        return True

    def _empty_backoff(self, kind: str, fid: str, key: str, now: float) -> None:
        """Данных у FotMob пока нет — повтор не раньше EXTRA_EMPTY_BACKOFF (без снимка интервал был бы 0 —
        запрос каждую секунду). Трансляция идущего матча — через обычный LTC_INTERVAL: лента вот-вот начнётся."""
        snap = store.get(self.conn, f"match:{fid}")
        live = bool(snap and snap["data"]["status"]["live"])
        self.extra_fail[key] = now + (config.LTC_INTERVAL if kind == "ltc" and live else config.EXTRA_EMPTY_BACKOFF)

    async def tick_extras(self, now: float, win: list[str] | None = None) -> list[tuple[str, str, bool | None]]:
        """Не больше EXTRA_PER_TICK запросов за такт; в лайве — фоновой задачей, лайв-цикл не ждёт."""
        if not self.fx.available():
            return []
        done = []
        for kind, fid, key in self.extras_plan(now, win)[:config.EXTRA_PER_TICK]:
            if not self.fx.available():
                break
            res = await self.refresh_extra(kind, fid, key, now)
            done.append((kind, fid, res))
            if res is not None:
                log.info("extra %s %s → %s", kind, fid, "ok" if res else "нет данных")
        return done

    async def _extras_bg(self, now: float, win: list[str]):
        try:
            await self.tick_extras(now, win)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("extras: ошибка (продолжаю)")

    # ================= расписание =================

    def _fixtures(self) -> list:
        s = store.get(self.conn, "fixtures")
        return s["data"] if s else []

    def window(self, now: float) -> list[str]:
        """Матчи в «окне»: от −75 мин до +2,5 ч от начала, после «завершён» — ещё 30 мин."""
        out = []
        cands = [(str(f["id"]), ts(f["kickoff"]), f["status"]) for f in self._fixtures()
                 if isinstance(f.get("id"), int) and f.get("kickoff")]
        cands += [(str(d), None, None) for d in config.DEBUG_LIVE_MATCHES]
        debug = {str(d) for d in config.DEBUG_LIVE_MATCHES}
        for fid, ko, fst in cands:
            # время известно и далеко от «сейчас» — снимок не читаем: window() зовут каждую секунду,
            # а разбор JSON всех матчей сезона — основная нагрузка сборщика в покое
            if ko is not None and fid not in debug and not (ko - config.WINDOW_BEFORE <= now <= ko + config.WINDOW_HARD_CAP):
                continue
            snap = store.get(self.conn, f"match:{fid}")
            st = (snap["data"]["status"] if snap else fst) or {}
            fin_seen = snap["data"].get("finished_seen_at") if snap else None
            if ko is None and snap and snap["data"].get("kickoff"):
                ko = ts(snap["data"]["kickoff"])
            if st.get("state") in ("postponed", "cancelled", "abandoned"):
                continue
            if ko is None:  # отладочный матч без данных — пока не узнаем время, держим в окне
                if not st.get("finished") or not fin_seen or now - fin_seen <= config.WINDOW_AFTER_FINISH:
                    out.append(fid)
                continue
            if fid not in debug and not (ko - config.WINDOW_BEFORE <= now <= ko + config.WINDOW_HARD_CAP):
                continue
            if st.get("finished"):
                if fin_seen and now - fin_seen <= config.WINDOW_AFTER_FINISH:
                    out.append(fid)
            elif st.get("live") or now <= ko + config.WINDOW_AFTER_START:
                out.append(fid)
        return list(dict.fromkeys(out))

    def backfill_ids(self, now: float) -> list[str]:
        """Матчи без снимка: все сыгранные в сезоне (свежие первыми) и все предстоящие (ближайшие первыми).
        Раньше из предстоящих брали только 3: четвёртый (кубковый, только что из жеребьёвки) открывался
        пустым и ждал заявки. Каждый матч докачивается один раз, по одному в BACKFILL_EVERY секунд."""
        fx = [f for f in self._fixtures() if isinstance(f.get("id"), int) and f.get("kickoff")]
        done = [f for f in fx if f["status"]["finished"]][::-1]
        upcoming = [f for f in fx if not f["status"]["finished"]
                    and f["status"]["state"] not in ("cancelled", "postponed")]
        return [str(f["id"]) for f in (*upcoming[:3], *done, *upcoming[3:])
                if not store.get(self.conn, f"match:{f['id']}")]

    async def tick_backfill(self, now: float) -> str | None:
        """Один матч за раз, не чаще раза в BACKFILL_EVERY секунд — бережно к источникам."""
        if now < getattr(self, "_backfill_due", 0.0):
            return None
        self._backfill_due = now + BACKFILL_EVERY
        ids = self.backfill_ids(now)
        if not ids:
            self._backfill_due = now + 600  # всё собрано — проверим снова через 10 мин
            return None
        fid = ids[0]
        m = await self.refresh_match(fid)
        log.info("backfill %s → %s (осталось %d)", fid, m and m["source"], len(ids) - 1)
        if not m:
            self._backfill_due = now + 120  # источник не ответил — не долбим
        return fid

    async def tick_demand(self, now: float, limit: int = 2) -> list[str]:
        """Заявки API: человек открыл матч, которого нет в снимках, и ждёт. Возвращает взятые id.
        Все источники упали — заявку на этот матч не повторяем DEMAND_RETRY секунд (клиент опрашивает часто)."""
        taken = []
        for fid in store.take_demand(self.conn, limit):
            taken.append(fid)
            if store.get(self.conn, f"match:{fid}") or now - self._demand_failed.get(fid, 0.0) < DEMAND_RETRY:
                continue
            m = await self.refresh_match(fid)
            log.info("demand %s → %s", fid, m and m["source"])
            if m:
                self._demand_failed.pop(fid, None)
            else:
                self._demand_failed[fid] = now
        return taken

    async def _demand_loop(self, stop: asyncio.Event):
        """Своя задача, а не шаг такта: команда/новости/видео идут до десятков секунд — заявка их не ждёт.
        Сюда же заявки на карточку игрока и текст новости: человек тоже ждёт (лимиты в минуту — прежние,
        плановое обновление состава остаётся в такте)."""
        while not stop.is_set():
            for step in (self.tick_demand, self._demand_players, self.tick_articles):
                try:
                    await step(time.time())
                except Exception:
                    log.exception("demand: ошибка в %s (продолжаю)", step.__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=DEMAND_POLL)
            except asyncio.TimeoutError:
                pass

    async def _demand_players(self, now: float) -> list[str]:
        return await self.tick_players(now, squad=False)

    def live_due(self, fid: str, now: float) -> bool:
        """Пора ли обновить матч в окне. Срок от редкого «idle»-обновления (до 30 мин) лайв не ждёт:
        открылось окно — сразу частый режим (иначе состав и счёт висели до конца idle-интервала)."""
        due = self.match_due.get(fid, 0)
        return now >= due or due - now > config.LIVE_INTERVAL

    def last_next(self, now: float) -> list[str]:
        fx = [f for f in self._fixtures() if isinstance(f.get("id"), int) and f.get("kickoff")]
        done = [f for f in fx if f["status"]["finished"]]
        upcoming = [f for f in fx if not f["status"]["finished"]
                    and f["status"]["state"] not in ("cancelled", "postponed") and ts(f["kickoff"]) > now - 4 * 3600]
        out = []
        if done:
            out.append(str(done[-1]["id"]))
        if upcoming:
            out.append(str(upcoming[0]["id"]))
        return out

    def write_state(self):
        with self.conn:
            for name, s in (*self.sources.items(), *self.media.items(), (self.fx.name, self.fx), (self.tr.name, self.tr)):
                store.put_source_state(self.conn, name, s.snapshot())
            store.put_source_state(self.conn, self.bot.name, self.bot.snapshot())
            store.put_source_state(self.conn, "_collector", {
                "pid": os.getpid(), "cycles": self.cycles, "last_team": self.last_team,
                "last_mapping": self.last_mapping, "last_news": self.last_news, "last_videos": self.last_videos,
                "last_cleanup": self.last_cleanup,
                "in_window": self.window(time.time()),
                "disabled": sorted(config.disabled_sources()),
            })

    async def run(self, stop: asyncio.Event):
        log.info("collector: старт; DB=%s; debug live=%s", config.DB_PATH, config.DEBUG_LIVE_MATCHES)
        next_state = 0.0
        if self.bot.configured():
            self._bot_task = asyncio.create_task(self.bot.run(stop))
            # рассылка голов по кнопке владельца — тот же бот и туннель (app/broadcast.py)
            self._broadcast_task = asyncio.create_task(broadcast.run(self.bot, stop))
            # «матч через 10 минут» — тот же бот (app/reminders.py)
            self._remind_task = asyncio.create_task(reminders.run(self.bot, self._fixtures, stop))
        while not stop.is_set():
            now = time.time()
            try:
                # человек открыл матч, которого нет в снимках, и ждёт — отдельной задачей (_demand_loop):
                # долгие обновления команды/новостей/игроков её не задерживают
                if self._demand_task is None or self._demand_task.done():
                    self._demand_task = asyncio.create_task(self._demand_loop(stop))
                if now - self.last_team >= config.TEAM_INTERVAL:
                    before = self._results_sig()
                    log.info("team: %s", await self.refresh_team())
                    if self._results_sig() != before:
                        self.settle_due = True
                if now - self.last_mapping >= config.MAPPING_INTERVAL:
                    log.info("mapping: %s", await self.refresh_mapping())
                win = self.window(now)
                # медиа — после команды (нужен состав для фильтра). Ленты качаются параллельно,
                # такт держат не дольше одного таймаута; в окне матча страницы ради картинок не открываем
                if now - self.last_news >= config.NEWS_INTERVAL:
                    r = await self.refresh_news(og_limit=0 if win else config.NEWS_OG_PER_CYCLE,
                                                article_limit=0 if win else config.ARTICLE_PER_CYCLE)
                    log.info("news: %s", {k: v for k, v in r.items() if k != "feeds"})
                    self.last_translate = 0.0      # свежие заголовки — переводим сразу, не ждём минуту
                if now - self.last_videos >= config.VIDEO_INTERVAL:
                    log.info("videos: %s", await self.refresh_videos())
                    self.last_translate = 0.0
                for fid in win:
                    if self.live_due(fid, now):
                        self.match_due[fid] = now + config.LIVE_INTERVAL
                        m = await self.refresh_match(fid, live=True)
                        if m:
                            log.info("live %s [%s] %s %s:%s %s %s'", fid, m["source"], m["home"]["name"],
                                     m["home"]["score"], m["away"]["score"], m["away"]["name"],
                                     m["status"]["minute"] or m["status"]["state"])
                for fid in self.last_next(now):
                    if fid not in win and now >= self.match_due.get(fid, 0):
                        self.match_due[fid] = now + config.IDLE_MATCH_INTERVAL
                        m = await self.refresh_match(fid)
                        log.info("idle %s → %s", fid, m and m["source"])
                # факты, тур, голоса, трансляция — фоновой задачей: медленный эндпоинт не задерживает лайв
                if self._extra_task is None or self._extra_task.done():
                    self._extra_task = asyncio.create_task(self._extras_bg(now, win))
                # заранее собрать все матчи сезона, сыгранные и предстоящие, — открываются мгновенно
                if not win:
                    await self.tick_backfill(now)
                # карточки игроков: заявки — всегда, плановое обновление состава — вне окна матча
                await self.tick_players(now, squad=not win)
                # тексты статей по заявкам API (человек ждёт) — и в окне матча, с лимитом в минуту
                await self.tick_articles(now)
                # очки прогнозов: после «завершён», при исправлении итога и раз в 10 мин
                await self.tick_settle(now)
                # суточная очистка — вне окна матча (в окне откладывается до его конца)
                if not win:
                    self.tick_cleanup(now)
                # эмблемы — фоновой задачей и только вне окна матча
                if not win and (self._crest_task is None or self._crest_task.done()):
                    self._crest_task = asyncio.create_task(self.tick_crests(now))
                # перевод заголовков/фактов для ?lang=en — фоновой задачей: Google не задерживает лайв
                if self._translate_task is None or self._translate_task.done():
                    self._translate_task = asyncio.create_task(self._translate_bg(now))
                # аватары — фоновой задачей: медленный туннель не должен задерживать лайв
                if self._avatar_task is None or self._avatar_task.done():
                    self._avatar_task = asyncio.create_task(self.tick_avatars(now))
                # бот: задача упала (не должна) — перезапускаем
                if self._bot_task is not None and self._bot_task.done() and not stop.is_set():
                    if not self._bot_task.cancelled() and self._bot_task.exception() is not None:
                        log.error("bot: задача упала: %r — перезапуск", self._bot_task.exception())
                    self._bot_task = asyncio.create_task(self.bot.run(stop))
                if now >= next_state:
                    self.write_state()
                    next_state = now + 5
                    with open(config.HEARTBEAT_FILE, "w") as f:
                        f.write(str(now))
            except Exception:
                log.exception("collector: ошибка такта (продолжаю)")
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
        self.write_state()


def iso_utc_date(t) -> str | None:
    return iso_utc(t)[:10] if t is not None else None


def _sofa_match(e: dict, info: dict) -> bool:
    if abs((e.get("startTimestamp") or 0) - (ts(info["kickoff"]) or 0)) > 3 * 3600:
        return False
    return same_team((e.get("homeTeam") or {}).get("name"), info["home"]) and \
        same_team((e.get("awayTeam") or {}).get("name"), info["away"])


def _ctx_from_team(team: dict) -> dict:
    names, last, dup = {}, {}, set()
    for line in (team.get("squad") or {}).values():
        for p in line:
            if not p.get("id"):
                continue
            names[name_key(p["name"])] = p["id"]
            ln = name_key(p["name"].split()[-1])
            if ln in last:
                dup.add(ln)
            last[ln] = p["id"]
    for d in dup:
        last.pop(d, None)
    return {"names": names, "last": last}


def _ctx_from_match(m: dict) -> dict:
    numbers, names, last, dup = {"home": {}, "away": {}}, {}, {}, set()
    for side in ("home", "away"):
        lu = (m.get("lineups") or {}).get(side) or {}
        for p in (lu.get("starters") or []) + (lu.get("subs") or []):
            if not p.get("id"):
                continue
            if p.get("number") is not None:
                numbers[side][str(p["number"])] = p["id"]
            names[name_key(p["name"])] = p["id"]
            ln = name_key((p["name"] or "").split()[-1])
            if ln in last:
                dup.add(ln)
            last[ln] = p["id"]
    for d in dup:
        last.pop(d, None)
    return {"numbers": numbers, "names": names, "last": last}


# ================= полнота снимка матча =================

def _score_state(m: dict) -> tuple:
    return (m["status"]["state"], m["home"].get("score"), m["away"].get("score"))


def keep_fuller(prev: dict | None, new: dict, now: float) -> bool:
    """True — новый снимок завершённого матча беднее прежнего (меньше пунктов available и не надмножество),
    счёт и статус не изменились, а прежний моложе KEEP_FULL_DAYS: прежний не заменяем.

    Пример: FotMob дал 18 пунктов, потом FotMob недоступен и ESPN приносит 6 — остаются 18."""
    if not prev or not new["status"]["finished"]:
        return False
    old = prev["data"]
    if not (old.get("status") or {}).get("finished") or _score_state(old) != _score_state(new):
        return False
    if now - prev["fetched_at"] >= config.KEEP_FULL_DAYS * 86400:
        return False
    a_old, a_new = set(old.get("available") or []), set(new.get("available") or [])
    return len(a_new) < len(a_old) and not a_new >= a_old


# блоки, которые в лайве берём из прошлого снимка, если в свежем их нет: ключ available → поле
LIVE_BLOCKS = ("ratings", "xg", "stats", "momentum", "shotmap", "zones")


def _block_at(prev: dict, block: str) -> float:
    """Когда блок прежнего снимка получен от источника: если его самого уже заимствовали — время оригинала."""
    b = (prev["data"].get("borrowed") or {}).get(block)
    return b["at"] if b else prev["fetched_at"]


def _copy_ratings(dst: dict, src: dict) -> bool:
    """Оценки игроков из прошлых составов в свежие: по id FotMob, иначе по стороне и имени."""
    n = 0
    for side in ("home", "away"):
        old = (src.get(side) or {})
        by_id, by_name = {}, {}
        for p in (old.get("starters") or []) + (old.get("subs") or []):
            if p.get("rating") is None:
                continue
            if p.get("id"):
                by_id[p["id"]] = p["rating"]
            if p.get("name"):
                by_name[name_key(p["name"])] = p["rating"]
        new = dst.get(side) or {}
        for p in (new.get("starters") or []) + (new.get("subs") or []):
            if p.get("rating") is not None:
                continue
            r = by_id.get(p.get("id")) if p.get("id") else None
            if r is None and p.get("name"):
                r = by_name.get(name_key(p["name"]))
            if r is not None:
                p["rating"] = r
                n += 1
    return n > 0


def borrow_live_blocks(prev: dict | None, m: dict, now: float) -> list[str]:
    """Идущий матч: свежесть важнее полноты, но блоки, которых нет в новом снимке (оценки, xG, статистика,
    давление, удары), берём из прошлого снимка того же матча, если им не больше LIVE_BORROW_MAX_AGE.
    Так экран не «мигает» блоками, когда FotMob на цикл-другой уступает резервному источнику.
    Что взято — в m["borrowed"] = {блок: {source, at}}; возвращает список взятых блоков."""
    m.pop("borrowed", None)
    if not prev or not m["status"]["live"]:
        return []
    old = prev["data"]
    have, had = set(m.get("available") or []), set(old.get("available") or [])
    borrowed = {}
    for block in LIVE_BLOCKS:
        # карта ударов без xG карту с xG не вытесняет
        poorer = block == "shotmap" and "shot_xg" in had and "shot_xg" not in have
        if (block in have and not poorer) or block not in had:
            continue
        at = _block_at(prev, block)
        if now - at > config.LIVE_BORROW_MAX_AGE:
            continue
        src = ((old.get("borrowed") or {}).get(block) or {}).get("source") or prev["source"]
        ok = False
        if block == "ratings":
            if not m.get("lineups"):
                m["lineups"] = old.get("lineups")
                ok = bool(m["lineups"])
            else:
                ok = _copy_ratings(m["lineups"], old.get("lineups") or {})
        elif block == "stats":
            if not (m.get("stats") or {}).get("all"):
                m["stats"] = old.get("stats")
                ok = True
        elif block == "xg":
            xg = next((x for x in (old.get("stats") or {}).get("all") or [] if x.get("key") == "xg"), None)
            if xg and (m.get("stats") or {}).get("all") is not None:
                m["stats"]["all"].append(xg)
                ok = True
        elif block == "momentum":
            m["momentum"] = old.get("momentum") or []
            ok = bool(m["momentum"])
        elif block == "shotmap":
            m["shots"] = old.get("shots") or []
            ok = bool(m["shots"])
        elif block == "zones":
            m["zones"] = old.get("zones")
            ok = bool(m["zones"])
        if ok:
            borrowed[block] = {"source": src, "at": at}
    if borrowed:
        m["available"] = compute_available(m)
        # xG статистики взяли вместе с блоком stats — помечаем и его тем же временем
        if "stats" in borrowed and "xg" in m["available"] and "xg" not in have:
            borrowed.setdefault("xg", borrowed["stats"])
        m["borrowed"] = borrowed
    return list(borrowed)


# блоки, которые есть только у FotMob и почти не меняются (стадион, судья, погода): при смене источника
# в любом состоянии матча берём из прошлого снимка того же матча; погоду — если ей не больше WEATHER_BORROW_MAX_AGE
STATIC_BLOCKS = ("venue_details", "referee_stats", "weather")
WEATHER_BORROW_MAX_AGE = 6 * 3600


def borrow_static_blocks(prev: dict | None, m: dict, now: float) -> list[str]:
    """Как borrow_live_blocks, но для справочных блоков FotMob; дописывает m["borrowed"]."""
    if not prev:
        return []
    old = prev["data"]
    have, had = set(m.get("available") or []), set(old.get("available") or [])
    borrowed = dict(m.get("borrowed") or {})
    for block in STATIC_BLOCKS:
        if block in have or block not in had:
            continue
        at = _block_at(prev, block)
        src = ((old.get("borrowed") or {}).get(block) or {}).get("source") or prev["source"]
        ok = False
        if block == "venue_details" and old.get("venue"):
            # название и город — тоже FotMob: у резервов стадион пишется по-своему («Santiago Bernabéu»)
            m["venue"] = {**(m.get("venue") or {}), **old["venue"]}
            ok = True
        elif block == "referee_stats" and old.get("referee_info"):
            if not m.get("referee") or same_person(m["referee"], old.get("referee")):
                m["referee"] = old.get("referee")
                m["referee_country"] = m.get("referee_country") or old.get("referee_country")
                m["referee_info"] = old["referee_info"]
                ok = True
        elif block == "weather" and old.get("weather") and now - at <= WEATHER_BORROW_MAX_AGE:
            m["weather"] = old["weather"]
            ok = True
        if ok:
            borrowed[block] = {"source": src, "at": at}
    if len(borrowed) > len(m.get("borrowed") or {}):
        m["available"] = compute_available(m)
        m["borrowed"] = borrowed
    return [b for b in borrowed if b in STATIC_BLOCKS]


# ================= CLI =================

def _result_of(m: dict | None) -> tuple | None:
    """Всё, от чего зависят очки: статус, счёт, голы (минута, сторона, автор, автогол, серия)."""
    if not m:
        return None
    goals = tuple((e.get("minute"), e.get("added"), e.get("side"), (e.get("player") or {}).get("id"),
                   bool(e.get("own_goal")), bool(e.get("shootout")))
                  for e in m.get("events") or [] if e.get("type") == "goal")
    return (m["status"]["state"], m["home"].get("score"), m["away"].get("score"), goals)


def _summary(m: dict | None) -> str:
    if not m:
        return "нет данных (все источники недоступны или нет сопоставления)"
    ev = m["events"]
    st = {x["key"]: f"{x['home']}-{x['away']}" for x in (m.get("stats") or {}).get("all", [])}
    return (f"[{m['source']}] {m['home']['name']} {m['home']['score']}:{m['away']['score']} {m['away']['name']} | "
            f"state={m['status']['state']} min={m['status']['minute']}{'+' + str(m['status']['added']) if m['status']['added'] else ''} | "
            f"events={len(ev)} goals={sum(1 for e in ev if e['type'] == 'goal')} shots={len(m['shots'])} "
            f"momentum={len(m['momentum'])} | clock={m['status']['label']} poss={st.get('possession')} "
            f"shots={st.get('shots_total')} xg={st.get('xg')} | available={','.join(m['available'])}")


async def _cli(args) -> int:
    conn = store.connect()
    c = Collector(conn)
    try:
        if args.cmd == "once":
            if args.what == "team":
                print(json.dumps(await c.refresh_team(), ensure_ascii=False))
            elif args.what == "mapping":
                print(json.dumps(await c.refresh_mapping(), ensure_ascii=False))
            elif args.what == "news":
                print(json.dumps(await c.refresh_news(), ensure_ascii=False))
                c.write_state()
            elif args.what == "videos":
                print(json.dumps(await c.refresh_videos(), ensure_ascii=False))
                c.write_state()
            elif args.what == "articles":
                snap = store.get(conn, "news")
                items = snap["data"]["items"] if snap else []
                n = await c._prefetch_articles(items, int(args.id) if args.id else config.ARTICLE_PER_CYCLE)
                print(json.dumps({"articles": n, "cycles": c.cycles}, ensure_ascii=False))
                c.write_state()
            elif args.what == "match":
                print(_summary(await c.refresh_match(args.id)))
            elif args.what == "extras":
                if not store.get(conn, f"ctx:fm:{args.id}"):
                    await c.refresh_match(args.id)
                meta = (store.get(conn, f"ctx:fm:{args.id}") or {}).get("data") or {}
                out = {}
                for kind, key in (("insights", f"insights:{args.id}"), ("round", meta.get("round_key")),
                                  ("vote", f"vote:{args.id}"), ("ltc", f"ltc:{args.id}")):
                    if key and (kind != "insights" or meta.get("insights_url")):
                        out[kind] = await c.refresh_extra(kind, str(args.id), key)
                print(json.dumps(out, ensure_ascii=False))
                c.write_state()
            elif args.what == "player":
                p = await c.refresh_player(args.id)
                print(json.dumps({k: p.get(k) for k in ("id", "name", "source", "available")} if p else None,
                                 ensure_ascii=False))
                c.write_state()
            elif args.what == "settle":
                res = await c.tick_settle(time.time(), force=True) or []
                print(json.dumps([r for r in res if r["result"] != "unchanged"], ensure_ascii=False))
            elif args.what == "cleanup":
                print(json.dumps(c.tick_cleanup(time.time(), force=True), ensure_ascii=False))
            elif args.what == "crests":
                print(json.dumps(await c.tick_crests(time.time()), ensure_ascii=False))
            elif args.what == "translate":
                print(json.dumps(await c.tick_translate(time.time(), force=True), ensure_ascii=False))
                c.write_state()
            elif args.what == "avatars":
                c.last_avatars = 0.0
                print(json.dumps(await c.tick_avatars(time.time(), limit=50), ensure_ascii=False))
            elif args.what == "players":
                done = []
                while True:
                    got = await c.tick_players(time.time(), per_tick=100)
                    done += got
                    if not c.players_due(time.time()):
                        break
                    if not got:  # упёрлись в лимит минуты — ждём
                        await asyncio.sleep(5)
                print(json.dumps({"players": len(done)}, ensure_ascii=False))
                c.write_state()
        elif args.cmd == "live":
            for i in range(args.cycles):
                t0 = time.time()
                m = await c.refresh_match(args.id, live=True)
                req = {n: s.requests for n, s in c.sources.items() if s.requests}
                print(f"{datetime.now(timezone.utc):%H:%M:%S} cycle {i + 1}: {_summary(m)} | requests={req} "
                      f"| {time.time() - t0:.1f}s", flush=True)
                if i + 1 < args.cycles:
                    await asyncio.sleep(max(0, args.interval - (time.time() - t0)))
            c.write_state()
        elif args.cmd == "find-live":
            day = datetime.now(timezone.utc).strftime("%Y%m%d")
            data = await c.fm.matches_on(day)
            for lg in data.get("leagues") or []:
                for mt in lg.get("matches") or []:
                    st = mt.get("status") or {}
                    if st.get("started") and not st.get("finished"):
                        print(mt.get("id"), lg.get("name"), "|", (mt.get("home") or {}).get("name"), st.get("scoreStr"),
                              (mt.get("away") or {}).get("name"), "|", (st.get("liveTime") or {}).get("short"))
    finally:
        await c.close()
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="python -m app.collector")
    sub = ap.add_subparsers(dest="cmd")
    o = sub.add_parser("once")
    o.add_argument("what", choices=["team", "mapping", "match", "extras", "news", "videos", "articles", "player", "players", "avatars", "settle", "translate",
                                    "cleanup", "crests"])
    o.add_argument("id", nargs="?")
    lv = sub.add_parser("live")
    lv.add_argument("id")
    lv.add_argument("--cycles", type=int, default=6)
    lv.add_argument("--interval", type=float, default=config.LIVE_INTERVAL)
    sub.add_parser("find-live")
    args = ap.parse_args()
    if args.cmd:
        sys.exit(asyncio.run(_cli(args)))

    async def daemon():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        conn = store.connect()
        c = Collector(conn)
        try:
            await c.run(stop)
        finally:
            await c.close()

    asyncio.run(daemon())


if __name__ == "__main__":
    main()
