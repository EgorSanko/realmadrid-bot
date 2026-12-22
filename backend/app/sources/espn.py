"""ESPN (без ключа) — с 15.12.2026 основной источник: FotMob закрылся.
Места на поле — по formationPlace (нумерация Opta), карта ударов — из ленты commentary (координаты сошлись
с FotMob с точностью ~1% поля на 23 матчах). Нет оценок, xG и давления: их добирает app/blend.py."""
import re

from .. import config
from ..model import (venue as venue_ref, ctx_team, empty_match, event, finish_match, img_league, img_player, img_team, iso_utc,
                     lineup_player, person, resolve_player, result_for, stat_list, status,
                     country_ref, formation_layout)
from .base import HttpxSource

SITE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
STANDINGS = "https://site.web.api.espn.com/apis/v2/sports/soccer"


class ESPN(HttpxSource):
    name = "espn"

    async def schedule(self, slug: str, upcoming: bool) -> dict:
        params = {"fixture": "true"} if upcoming else None
        return await self.get(f"{SITE}/{slug}/teams/{config.ESPN_TEAM_ID}/schedule", params,
                              kind="schedule_next" if upcoming else "schedule_past")

    async def summary(self, slug: str, event_id) -> dict:
        return await self.get(f"{SITE}/{slug}/summary", {"event": event_id}, kind="summary")

    async def standings(self, slug: str) -> dict:
        return await self.get(f"{STANDINGS}/{slug}/standings", kind="standings")

    async def roster(self, slug: str = "esp.1") -> dict:
        return await self.get(f"{SITE}/{slug}/teams/{config.ESPN_TEAM_ID}/roster", kind="roster")


_CLOCK = re.compile(r"(\d+)'?\s*(?:\+\s*(\d+))?")


def _clock(v) -> tuple[int | None, int | None]:
    m = _CLOCK.search(str(v or ""))
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2)) if m.group(2) else None


def _status(st: dict) -> dict:
    t = st.get("type") or {}
    name, state = t.get("name") or "", t.get("state")
    if "POSTPONED" in name:
        return status("postponed", label=t.get("shortDetail"))
    if "CANCELED" in name or "CANCELLED" in name:
        return status("cancelled", label=t.get("shortDetail"))
    if "ABANDONED" in name:
        return status("abandoned", label=t.get("shortDetail"))
    if state == "post" or t.get("completed"):
        return status("finished", label=t.get("shortDetail") or "FT")
    if state == "in":
        if "HALFTIME" in name:
            return status("halftime", 45, label="HT")
        mi, add = _clock(st.get("displayClock"))
        return status("live", mi, add, label=st.get("displayClock"))
    return status("scheduled", label=t.get("shortDetail"))


def _score(v):
    if isinstance(v, dict):
        v = v.get("displayValue", v.get("value"))
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


_STATS = {
    "possessionPct": "possession", "totalShots": "shots_total", "shotsOnTarget": "shots_on_target",
    "blockedShots": "shots_blocked", "wonCorners": "corners", "totalPasses": "passes_total",
    "accuratePasses": "passes_accurate", "accurateLongBalls": "long_balls_accurate",
    "accurateCrosses": "crosses_accurate", "totalTackles": "tackles", "interceptions": "interceptions",
    "totalClearance": "clearances", "saves": "saves", "foulsCommitted": "fouls", "offsides": "offsides",
    "yellowCards": "yellow_cards", "redCards": "red_cards",
}


# «точных (процент)»: (точные, всего) → показатель каталога
_ACCURACY = {"accuratePasses": "totalPasses", "accurateLongBalls": "totalLongBalls", "accurateCrosses": "totalCrosses"}

# места Opta по линиям, в линии — справа налево (как x у FotMob); сверено со снимками FotMob
_SLOTS = {
    "4-4-2": ((2, 5, 6, 3), (7, 4, 8, 11), (10, 9)),
    "4-2-3-1": ((2, 5, 6, 3), (8, 4), (7, 10, 11), (9,)),
    "4-3-3": ((2, 5, 6, 3), (7, 4, 8), (10, 9, 11)),
    "4-5-1": ((2, 5, 6, 3), (7, 4, 10, 8, 11), (9,)),
    "4-1-4-1": ((2, 5, 6, 3), (4,), (7, 8, 10, 11), (9,)),
    "3-5-2": ((6, 5, 4), (2, 7, 11, 8, 3), (10, 9)),
    "5-3-2": ((2, 6, 5, 4, 3), (7, 8, 11), (10, 9)),
    "3-4-3": ((6, 5, 4), (2, 7, 8, 3), (10, 9, 11)),
    "3-4-2-1": ((6, 5, 4), (2, 7, 8, 3), (10, 11), (9,)),
}


def _depth(abbr: str) -> float:
    a = abbr.split("-")[0]
    if a in ("G", "GK"):
        return 0
    if a in ("LB", "RB", "CD", "CB", "SW", "D"):
        return 1
    if a in ("LWB", "RWB"):
        return 1.5
    if a == "DM":
        return 2
    if a in ("CM", "M"):
        return 3
    if a in ("LM", "RM"):
        return 3.5
    if a.startswith("AM"):
        return 4
    return 5


def _lateral(abbr: str) -> int:
    """Справа (−1) налево (+1), как x у FotMob."""
    if abbr.endswith("-R") or (abbr[:1] == "R" and "-" not in abbr):
        return -2 if abbr[:1] == "R" else -1
    if abbr.endswith("-L") or (abbr[:1] == "L" and "-" not in abbr):
        return 2 if abbr[:1] == "L" else 1
    return 0


def positions(formation: str | None, starters: list[dict]) -> dict:
    """{formationPlace: (x, y)}. Схемы нет в таблице — расставляем по амплуа (CD-L, RM, AM…)."""
    spots = formation_layout(formation, len(starters))
    by_place = {int(x.get("formationPlace") or 0): x for x in starters}
    if not spots or len(starters) != 11 or set(by_place) != set(range(1, 12)):
        return {}
    lines = _SLOTS.get(formation)
    if lines:
        order = [1, *(n for ln in lines for n in ln)]
    else:
        abbr = {n: str((x.get("position") or {}).get("abbreviation") or "") for n, x in by_place.items()}
        rest = sorted((n for n in by_place if n != 1), key=lambda n: _depth(abbr[n]))
        order = [1]
        for size in (int(k) for k in formation.split("-")):
            order += sorted(rest[:size], key=lambda n: _lateral(abbr[n]))
            rest = rest[size:]
    return dict(zip(order, spots))


_SHOT_TYPES = {"shot-on-target": "saved", "shot-blocked": "blocked", "shot-off-target": "miss",
               "shot-hit-woodwork": "post", "penalty---scored": "goal", "penalty---saved": "saved",
               "penalty---missed": "miss", "penalty---hit-woodwork": "post"}


def _shot_outcome(ty: str) -> str | None:
    return _SHOT_TYPES.get(ty) or ("goal" if ty == "goal" or ty.startswith("goal---") else None)


def _plays(raw: dict):
    for c in raw.get("commentary") or []:
        p = c.get("play") or {}
        yield c, p, ((p.get("type") or {}).get("type") or "").lower()


def _shots(raw: dict, side_by_name: dict, ctx: dict) -> list:
    out = []
    for c, p, ty in _plays(raw):
        outcome = _shot_outcome(ty)
        side = side_by_name.get((p.get("team") or {}).get("displayName"))
        per = (p.get("period") or {}).get("number")
        x, y = p.get("fieldPositionX"), p.get("fieldPositionY")
        if not outcome or not side or x is None or y is None or (per or 0) > 4:   # 5 — серия пенальти
            continue
        mi, add = _clock((p.get("clock") or {}).get("displayValue"))
        name = ((p.get("participants") or [{}])[0].get("athlete") or {}).get("displayName")
        text = (p.get("text") or c.get("text") or "").lower()
        out.append({
            "x": x, "y": y, "minute": mi, "added": add, "side": side,
            "player": person(name=name, fotmob_id=resolve_player(ctx, side, None, name)),
            "outcome": outcome, "own_goal": False, "xg": None, "xgot": None,
            "situation": "Penalty" if ty.startswith("penalty") else "FreeKick" if "free kick" in text or ty.endswith("free-kick")
            else "FromCorner" if "following a corner" in text else "FastBreak" if "fast break" in text else "RegularPlay",
            "body": "LeftFoot" if "left footed" in text else "RightFoot" if "right footed" in text
            else "Header" if "header" in text else None,
            "period": {1: "FirstHalf", 2: "SecondHalf"}.get(per),
        })
    return out


# лента: тип ESPN → (тип записи у нас, русский шаблон)
_LINES = {
    "goal": ("goal", "Гол! {p}{a}"), "penalty---scored": ("penalty_goal", "Гол с пенальти! {p}"),
    "own-goal": ("own_goal", "Автогол: {p}"),
    "penalty---saved": ("penalty_saved", "Вратарь отбил пенальти: бил {p}"),
    "penalty---missed": ("penalty_missed", "Не забил пенальти {p}"),
    "penalty---hit-woodwork": ("penalty_missed", "Пенальти в штангу или перекладину: бил {p}"),
    "yellow-card": ("yellow", "Жёлтая карточка: {p}"), "red-card": ("red", "Красная карточка: {p}"),
    "substitution": ("sub", "Замена: вышел {p}, ушёл {q}"),
    "shot-on-target": ("chance", "Удар в створ, вратарь на месте: {p}{a}"),
    "shot-off-target": ("chance", "Удар мимо: {p}{a}"), "shot-blocked": ("chance", "Удар заблокирован: {p}{a}"),
    "shot-hit-woodwork": ("chance", "Штанга или перекладина! {p}{a}"),
    "corner-awarded": ("comment", "Угловой: {t}"), "foul": ("comment", "Фол: {p}"), "offside": ("comment", "Офсайд: {t}"),
    "handball": ("comment", "Игра рукой: {p}"), "start-delay": ("comment", "Игра остановлена"),
    "end-delay": ("comment", "Игра возобновлена"), "kickoff": ("comment", "Матч начался"),
    "halftime": ("summary", "Первый тайм окончен"), "start-2nd-half": ("comment", "Начался второй тайм"),
    "end-regular-time": ("summary", "Основное время истекло"),
}


_ADDED = re.compile(r"announced (\d+) minutes? of added time")
_PLAIN = (("lineups are announced", "Составы объявлены, команды разминаются"), ("first half begins", "Первый тайм начался"),
          ("second half begins", "Второй тайм начался"), ("first half ends", "Первый тайм окончен"),
          ("second half ends", "Второй тайм окончен"), ("match ends", "Матч окончен"))


_WHO = ((re.compile(r"^(\w.*?) \([^)]*\) wins a free kick"), "Заработал штрафной: {}"),
        (re.compile(r"^Foul by (.+?) \("), "Фол: {}"), (re.compile(r"^Penalty conceded by (.+?) \("), "Привёз пенальти: {}"),
        (re.compile(r"^VAR Decision: No Goal"), "VAR: гол отменён"), (re.compile(r"^GOAL OVERTURNED BY VAR: (.+?) \("), "VAR отменил гол: {}"),
        (re.compile(r"^VAR Decision: Goal .*\((.+?)\)"), "VAR: гол засчитан ({})"),
        (re.compile(r"^VAR Decision: No Penalty (.+?)\.?$"), "VAR: пенальти не будет ({})"),
        (re.compile(r"^VAR Decision: Penalty (.+?)\.?$"), "VAR: пенальти ({})"),
        (re.compile(r"^VAR Decision: Card upgraded (.+?) \("), "VAR: карточка стала строже — {}"))


def _plain_ru(text: str) -> str | None:
    m = _ADDED.search(text)
    if m:
        return f"Добавлено минут: {m.group(1)}"
    for rx, ru in _WHO:
        m = rx.search(text)
        if m:
            return ru.format(*m.groups())
    return next((ru for en, ru in _PLAIN if text.lower().startswith(en)), None)


def normalize_commentary(raw: dict, ctx: dict | None = None) -> dict | None:
    """Лента матча, новые записи первыми. text — оригинал, text_ru — по типу события: имена не искажены,
    чего шаблон не знает (VAR, отмены) — остаётся только оригинал."""
    side_by_name = _sides_by_name(raw)
    items = []
    for c, p, ty in _plays(raw):
        text = str(c.get("text") or "").strip()
        if not text:
            continue
        kind, tpl = _LINES.get(ty) or (_LINES["goal"] if ty.startswith("goal---") else
                                       ("var", None) if ty.startswith("var") else ("comment", None))
        if kind == "yellow" and "second yellow" in text.lower():
            kind, tpl = "second_yellow", "Вторая жёлтая и удаление: {p}"
        names = [n for n in ((x.get("athlete") or {}).get("displayName") for x in p.get("participants") or []) if n]
        team = (p.get("team") or {}).get("displayName")
        ru = None
        if tpl and not ("{p}" in tpl and not names) and not ("{q}" in tpl and len(names) < 2) and not ("{t}" in tpl and not team):
            helped = f" (передача: {names[1]})" if len(names) > 1 else ""
            ru = tpl.format(p=names[0] if names else "", q=names[1] if len(names) > 1 else "", a=helped, t=team)
        else:
            ru = _plain_ru(text)
        mi, add = _clock((c.get("time") or {}).get("displayValue"))
        side = side_by_name.get(team)
        items.append({
            "id": str(p.get("id") or f"s{c.get('sequence')}"), "minute": mi, "added": add, "type": kind,
            "side": side if kind not in ("comment", "summary") else None, "text": text[:2000], "text_ru": ru,
            "players": [person(name=n, fotmob_id=resolve_player(ctx, side, None, n)) for n in names[:2]],
        })
    items = list({i["id"]: i for i in items}.values())[::-1][:400]
    return {"lang": "en", "items": items, "updated": None} if items else None


def _sides_by_name(raw: dict) -> dict:
    comp = ((raw.get("header") or {}).get("competitions") or [{}])[0]
    return {(c.get("team") or {}).get("displayName"): c.get("homeAway") for c in comp.get("competitors") or []}


def normalize_match(raw: dict, ctx: dict | None = None) -> dict:
    ctx = ctx or {}
    m = empty_match()
    comp = ((raw.get("header") or {}).get("competitions") or [{}])[0]
    eid = comp.get("id") or (raw.get("header") or {}).get("id")
    fm_id = ctx.get("match_id")
    m["id"] = fm_id or (f"espn:{eid}" if eid else None)
    m["ids"].update(fotmob=fm_id, espn=eid)
    m["kickoff"] = iso_utc(comp.get("date"))
    m["status"] = _status(comp.get("status") or {})
    slug = ((raw.get("header") or {}).get("league") or {}).get("slug")
    lid = config.ESPN_TO_FM_LEAGUE.get(slug)
    m["tournament"] = {"id": lid, "name": ((raw.get("header") or {}).get("league") or {}).get("name"),
                       "round": None, "logo": img_league(lid)}
    gi = raw.get("gameInfo") or {}
    v = gi.get("venue") or {}
    m["venue"] = venue_ref(v.get("fullName"), (v.get("address") or {}).get("city"), (v.get("address") or {}).get("country"))
    m["attendance"] = gi.get("attendance")
    ref = next((o for o in gi.get("officials") or [] if "referee" in str((o.get("position") or {}).get("name", "")).lower()
                or o.get("order") == 1), None)
    m["referee"] = (ref or {}).get("displayName") or (ref or {}).get("fullName")

    started = m["status"]["state"] not in ("scheduled", "postponed", "cancelled")
    side_of = {}
    for c in comp.get("competitors") or []:
        key = c.get("homeAway")
        if key not in ("home", "away"):
            continue
        t = c.get("team") or {}
        side_of[str(t.get("id"))] = key
        fm_team = config.TEAM_ID if str(t.get("id")) == config.ESPN_TEAM_ID else ctx_team(ctx, t.get("id"))
        ls = c.get("linescores") or []
        m[key].update(id=fm_team, name=t.get("displayName") or t.get("name"),
                      short=t.get("shortDisplayName") or t.get("abbreviation"),
                      score=_score(c.get("score")) if started else None,
                      ht_score=_score(ls[0]) if ls else None, logo=img_team(fm_team))

    score = [0, 0]
    subs_in, subs_out = {}, {}
    for k in raw.get("keyEvents") or []:
        ty = ((k.get("type") or {}).get("type") or "").lower()
        mi, add = _clock((k.get("clock") or {}).get("displayValue"))
        side = side_of.get(str((k.get("team") or {}).get("id")))
        parts = [(p.get("athlete") or {}) for p in k.get("participants") or []]
        nm = lambda i: parts[i].get("displayName") if len(parts) > i else None  # noqa: E731
        if k.get("scoringPlay") or ty.startswith("goal") or ty in ("penalty---scored", "own-goal"):
            if side:
                score[0 if side == "home" else 1] += 1
            own = "own" in ty
            m["events"].append(event(
                "goal", mi, add, side,
                player=person(name=nm(0), fotmob_id=resolve_player(ctx, side, None, nm(0))),
                assist=person(name=nm(1), fotmob_id=resolve_player(ctx, side, None, nm(1))) if nm(1) and not own else None,
                own_goal=own, penalty="penalty" in ty, shootout=False, score=list(score)))
        elif ty in ("yellow-card", "red-card"):
            card = "red" if ty == "red-card" else "yellow"
            if card == "red" and "second yellow" in (k.get("text") or "").lower():
                card = "second_yellow"
            m["events"].append(event("card", mi, add, side, card=card,
                                     player=person(name=nm(0), fotmob_id=resolve_player(ctx, side, None, nm(0))),
                                     reason=None))
        elif ty == "substitution":
            subs_in[nm(0)], subs_out[nm(1)] = mi, mi
            m["events"].append(event(
                "sub", mi, add, side,
                player_in=person(name=nm(0), fotmob_id=resolve_player(ctx, side, None, nm(0))),
                player_out=person(name=nm(1), fotmob_id=resolve_player(ctx, side, None, nm(1))),
                injury="injury" in (k.get("text") or "").lower()))
        elif ty in ("halftime", "end-regular-time"):
            m["events"].append(event("period", 45 if ty == "halftime" else 90, None, None,
                                     label="HT" if ty == "halftime" else "FT", score=list(score)))
    rosters = raw.get("rosters") or []
    if any(r.get("roster") for r in rosters):
        m["lineups"] = {"confirmed": True}
        for r in rosters:
            key = r.get("homeAway")
            if key not in ("home", "away"):
                continue

            roster = r.get("roster") or []
            spots = positions(r.get("formation"), [x for x in roster if x.get("starter")])

            def pl(x):
                a = x.get("athlete") or {}
                px, py = spots.get(int(x.get("formationPlace") or 0), (None, None)) if x.get("starter") else (None, None)
                name = a.get("displayName")
                return lineup_player(
                    name, x.get("jersey"), fotmob_id=resolve_player(ctx, key, x.get("jersey"), name),
                    position=((x.get("position") or {}).get("abbreviation")), rating=None, x=px, y=py,
                    captain=False, sub_in=subs_in.get(name), sub_out=subs_out.get(name), source_id=a.get("id"))

            m["lineups"][key] = {
                "team_id": m[key]["id"], "formation": r.get("formation"), "rating": None, "coach": None,
                "starters": [pl(x) for x in sorted((x for x in roster if x.get("starter")),
                                                    key=lambda x: int(x.get("formationPlace") or 99))],
                "subs": [pl(x) for x in roster if not x.get("starter")],
                "unavailable": [],
            }
        if "away" not in m["lineups"] or "home" not in m["lineups"]:
            m["lineups"] = None

    teams = (raw.get("boxscore") or {}).get("teams") or []
    pairs = {}
    by_side = {}
    for t in teams:
        key = side_of.get(str((t.get("team") or {}).get("id")))
        if key:
            by_side[key] = {s.get("name"): s.get("displayValue") for s in t.get("statistics") or []}
    if "home" in by_side and "away" in by_side:
        for src, our in _STATS.items():
            if src in by_side["home"] or src in by_side["away"]:
                pairs[our] = (by_side["home"].get(src), by_side["away"].get(src))
        pcts = {_STATS[ok]: tuple(_percent(by_side[s].get(ok), by_side[s].get(total)) for s in ("home", "away"))
                for ok, total in _ACCURACY.items()}
        m["shots"] = _shots(raw, _sides_by_name(raw), ctx)
        pairs.update(_shot_stats(m["shots"], pairs.get("shots_total")))
        st = stat_list(pairs, pcts)
        m["stats"] = {"all": st, "first_half": [], "second_half": []} if st else None

    form = {}
    for t in raw.get("lastFiveGames") or []:
        key = side_of.get(str((t.get("team") or {}).get("id")))
        if key:
            # id соперника у ESPN — не FotMob: эмблему по нему не получить
            form[key] = [{"result": e.get("gameResult"), "score": e.get("score"), "kickoff": iso_utc(e.get("gameDate")),
                          "opponent": None}
                         for e in t.get("events") or []]
    if len(form) == 2:
        m["form"] = form
    return finish_match(m, "espn")


def _percent(part, total) -> int | None:
    a, b = _score(part), _score(total)
    return round(100 * a / b) if a is not None and b else None


def _shot_stats(shots: list, total) -> dict:
    """Мимо, штанги, из штрафной — считаем по ленте, только если она полная (совпала с общим числом ударов)."""
    n = {s: [x for x in shots if x["side"] == s] for s in ("home", "away")}
    if not shots or not total or any(_score(t) != len(n[s]) for s, t in zip(("home", "away"), total)):
        return {}

    def count(ok):
        return tuple(sum(1 for x in n[s] if ok(x)) for s in ("home", "away"))

    def inside(x):
        return x["x"] >= 84 and 21 <= x["y"] <= 79

    return {"shots_off_target": count(lambda x: x["outcome"] == "miss"),
            "shots_woodwork": count(lambda x: x["outcome"] == "post"),
            "shots_inside_box": count(inside), "shots_outside_box": count(lambda x: not inside(x))}


def normalize_fixtures(schedules: dict[str, list[dict]], ctx: dict | None = None) -> list:
    """schedules = {slug: [schedule_json, ...]} (прошедшие и будущие)."""
    ctx = ctx or {}
    matches = ctx.get("matches") or {}
    out, seen = [], set()
    for slug, payloads in schedules.items():
        lid = config.ESPN_TO_FM_LEAGUE.get(slug)
        if not lid:
            continue
        for payload in payloads:
            for ev in (payload or {}).get("events") or []:
                if ev.get("id") in seen:
                    continue
                seen.add(ev.get("id"))
                comp = (ev.get("competitions") or [{}])[0]
                st = _status(comp.get("status") or ev.get("status") or {})
                started = st["state"] not in ("scheduled", "postponed", "cancelled")
                # время не назначено: ESPN пишет в статусе «TBD» (и timeValid=false), date — заглушка
                raw_st = comp.get("status") or ev.get("status") or {}
                tbd = not started and (comp.get("timeValid") is False
                                       or str((raw_st.get("type") or {}).get("detail") or "").strip().upper() == "TBD")
                sides = {}
                for c in comp.get("competitors") or []:
                    t = c.get("team") or {}
                    tid = str(t.get("id"))
                    fm = config.TEAM_ID if tid == config.ESPN_TEAM_ID else ctx_team(ctx, tid)
                    sides[c.get("homeAway")] = {"id": fm, "espn_id": tid, "name": t.get("displayName"),
                                                "score": _score(c.get("score")) if started else None,
                                                "logo": img_team(fm)}
                h, a = sides.get("home") or {}, sides.get("away") or {}
                fm_match = matches.get(str(ev.get("id")))
                out.append({
                    "id": int(fm_match) if fm_match else f"espn:{ev.get('id')}",
                    "ids": {"fotmob": int(fm_match) if fm_match else None, "sofascore": None,
                            "espn": ev.get("id"), "livescore": None, "espn_league": slug},
                    "kickoff": iso_utc(comp.get("date") or ev.get("date")),
                    "time_tbd": tbd, "date_tbd": False,
                    "tournament": {"id": lid, "name": config.LEAGUES[lid]["name"], "round": None,
                                   "logo": img_league(lid)},
                    "home": {k: h.get(k) for k in ("id", "name", "score", "logo")},
                    "away": {k: a.get(k) for k in ("id", "name", "score", "logo")},
                    "_espn_team_ids": [h.get("espn_id"), a.get("espn_id")],
                    "status": st,
                    "is_home": h.get("espn_id") == config.ESPN_TEAM_ID,
                    "result": result_for(config.ESPN_TEAM_ID, h.get("espn_id"), h.get("score"), a.get("score"))
                    if st["finished"] else None,
                })
    out.sort(key=lambda x: x["kickoff"] or "")
    return out


def normalize_table(raw: dict, lid: int, ctx: dict | None = None) -> dict | None:
    ch = (raw.get("children") or [None])[0]
    if not ch:
        return None
    entries = (ch.get("standings") or {}).get("entries") or []
    rows = []
    for e in entries:
        t = e.get("team") or {}
        s = {x.get("name"): x.get("value") for x in e.get("stats") or []}
        fm = config.TEAM_ID if str(t.get("id")) == config.ESPN_TEAM_ID else ctx_team(ctx, t.get("id"))
        note = e.get("note") or {}
        rows.append({
            "pos": int(s.get("rank") or 0) or None,
            "team": {"id": fm, "name": t.get("displayName"), "short": t.get("shortDisplayName") or t.get("displayName"),
                     "logo": img_team(fm)},
            "played": _score(s.get("gamesPlayed")), "w": _score(s.get("wins")), "d": _score(s.get("ties")),
            "l": _score(s.get("losses")), "gf": _score(s.get("pointsFor")), "ga": _score(s.get("pointsAgainst")),
            "gd": _score(s.get("pointDifferential")), "pts": _score(s.get("points")),
            "zone": {"label": note.get("description"), "color": "#" + note["color"].lstrip("#") if note.get("color") else None}
            if note else None,
            "is_us": str(t.get("id")) == config.ESPN_TEAM_ID,
        })
    rows.sort(key=lambda r: r["pos"] or 999)
    return {"league": {"id": lid, "name": config.LEAGUES[lid]["name"], "logo": img_league(lid)}, "rows": rows}


def normalize_team(raw: dict, ctx: dict | None = None) -> dict:
    lines = {"G": "goalkeepers", "D": "defenders", "M": "midfielders", "F": "attackers"}
    squad = {v: [] for v in lines.values()}
    injuries = []
    for a in raw.get("athletes") or []:
        pos = ((a.get("position") or {}).get("abbreviation") or "")[:1].upper()
        line = lines.get(pos)
        if not line:
            continue
        name = a.get("displayName")
        fm = resolve_player(ctx, None, None, name)
        inj = a.get("injuries") or []
        squad[line].append({
            "id": fm, "name": name, "number": _score(a.get("jersey")), "position": (a.get("position") or {}).get("abbreviation"),
            "age": a.get("age"), "birth": (a.get("dateOfBirth") or "")[:10] or None, "height": round(a["height"] * 2.54) if a.get("height") else None,
            "country": country_ref((a.get("citizenshipCountry") or {}).get("abbreviation"), a.get("citizenship"))
            or {"code": None, "name": a.get("citizenship"), "flag": None},
            "photo": img_player(fm), "rating": None, "goals": None, "assists": None, "yellow": None, "red": None,
            "value_eur": None, "injured": bool(inj),
        })
        if inj:
            injuries.append({"id": fm, "name": name, "photo": img_player(fm),
                             "type": (inj[0].get("type") or {}).get("description") or inj[0].get("status"),
                             "expected_return": None})
    avail = ["squad"] + (["player_photos"] if any(p["photo"] for ln in squad.values() for p in ln) else [])
    if injuries:
        avail.append("injuries")
    return {"team": {"id": config.TEAM_ID, "name": "Real Madrid", "logo": img_team(config.TEAM_ID)},
            "venue": None, "coach": None, "squad": squad, "injuries": injuries, "leaders": None, "transfers": None,
            "source": "espn", "available": avail,
            "_coaches": [c.get("lastName") for c in raw.get("coach") or [] if c.get("lastName")]}
