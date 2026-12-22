"""«Солянка»: один матч из нескольких источников.

Основа — снимок главного источника (счёт, статус, события, составы). Чего в нём нет, добираем блоками
из других; блок целиком от одного источника, чтобы числа внутри него не противоречили друг другу.
Что откуда — в m["mixed"] = {блок: источник}. Счёт, статус и события основы не трогаем никогда.
"""
from .model import compute_available, name_key, stat_list

PERIODS = ("all", "first_half", "second_half")
_PLAIN = {"momentum": "momentum", "potm": "potm", "h2h": "h2h", "form": "form", "highlights": "highlights",
          "zones": "zones", "weather": "weather"}


def _players(side: dict | None) -> list[dict]:
    return ((side or {}).get("starters") or []) + ((side or {}).get("subs") or [])


def find_player(players: list[dict], p: dict) -> dict | None:
    """Тот же игрок в составе другой команды данных: id FotMob → полное имя → номер вместе с фамилией."""
    if p.get("id"):
        hit = next((x for x in players if x.get("id") and str(x["id"]) == str(p["id"])), None)
        if hit:
            return hit
    k = name_key(p.get("name"))
    if not k:
        return None
    hits = [x for x in players if name_key(x.get("name")) == k]
    if len(hits) == 1:
        return hits[0]
    if p.get("number") is not None:
        hits = [x for x in players if x.get("number") == p["number"]]
        if len(hits) == 1:
            a, b = (name_key((n or " ").split(" ")[-1]) for n in (p.get("name"), hits[0].get("name")))
            if a and b and (a == b or a in name_key(hits[0].get("name")) or b in k):
                return hits[0]
    return None


def copy_ratings(dst: dict | None, src: dict | None) -> bool:
    n = 0
    for side in ("home", "away"):
        pool = [p for p in _players((src or {}).get(side)) if p.get("rating") is not None]
        for p in _players((dst or {}).get(side)):
            if p.get("rating") is None:
                hit = find_player(pool, p)
                if hit:
                    p["rating"] = hit["rating"]
                    n += 1
    return n > 0


def merge_stats(dst: dict | None, src: dict | None) -> tuple[dict | None, bool]:
    """Показатели, которых нет у основы. Свои значения основы не заменяем."""
    if not src:
        return dst, False
    out, added = {}, False
    for per in PERIODS:
        mine = list((dst or {}).get(per) or [])
        have = {x["key"] for x in mine}
        extra = [x for x in src.get(per) or [] if x["key"] not in have]
        added |= bool(extra)
        order = [x["key"] for x in stat_list({x["key"]: (x["home"], x["away"]) for x in mine + extra})]
        out[per] = sorted(mine + extra, key=lambda x: order.index(x["key"]) if x["key"] in order else 999)
    return (out if out["all"] else dst), added


def _same_referee(a: str | None, b: str | None) -> bool:
    """«Alejandro José Hernández Hernández» и «Alejandro Hernandez» — один человек: совпали имя и фамилия."""
    x, y = name_key(a).split(), name_key(b).split()
    if not x or not y:
        return False
    if len(x) == 1 or len(y) == 1:      # name_key склеивает слова — сравниваем по исходным
        x, y = [name_key(w) for w in str(a).split()], [name_key(w) for w in str(b).split()]
    return x[0] == y[0] and bool(set(x[1:]) & set(y[1:]))


def fill(m: dict, other: dict | None, source: str) -> list[str]:
    """Добрать в m блоки, которых в нём нет, из other. Возвращает список взятых блоков."""
    if not other:
        return []
    have, theirs = set(compute_available(m)), set(compute_available(other))
    mixed = dict(m.get("mixed") or {})
    got = []

    if "lineups" not in have and "lineups" in theirs:
        m["lineups"] = other["lineups"]
        got.append("lineups")
    elif "ratings" not in have and copy_ratings(m.get("lineups"), other.get("lineups")):
        got.append("ratings")
    for side in ("home", "away"):
        mine, src = (m.get("lineups") or {}).get(side), (other.get("lineups") or {}).get(side)
        if mine and src and mine is not src:
            for k in ("coach", "unavailable", "rating"):
                if not mine.get(k) and src.get(k):
                    mine[k] = src[k]
        if mine and mine.get("unavailable"):      # список травм обновляют и после матча: кто был в заявке — не «не играл»
            mine["unavailable"] = [u for u in mine["unavailable"] if not find_player(_players(mine), u)]
    m["stats"], added = merge_stats(m.get("stats"), other.get("stats"))
    if added:
        got.append("stats")
    # карта ударов — целиком от одного источника: с xG предпочтительнее, чем без него
    if "shotmap" in theirs and ("shotmap" not in have or ("shot_xg" in theirs and "shot_xg" not in have)):
        m["shots"] = other["shots"]
        got.append("shotmap")
    for block, field in _PLAIN.items():
        if block not in have and block in theirs:
            m[field] = other[field]
            got.append(block)
    if "referee" not in have and "referee" in theirs:
        m["referee"] = other["referee"]
        m["referee_country"] = m.get("referee_country") or other.get("referee_country")
        got.append("referee")
    if "referee_stats" not in have and "referee_stats" in theirs and _same_referee(m.get("referee"), other.get("referee")):
        m["referee_info"] = other["referee_info"]
        got.append("referee_stats")
    if "venue_details" not in have and "venue_details" in theirs:
        m["venue"] = {**(m.get("venue") or {}), **other["venue"]}
        got.append("venue_details")
    rnd = (other.get("tournament") or {}).get("round")
    if rnd and m.get("tournament") and not m["tournament"].get("round"):
        m["tournament"]["round"] = rnd
    if m.get("attendance") is None and other.get("attendance"):
        m["attendance"] = other["attendance"]
    if got:
        prev = other.get("mixed") or {}
        mixed.update({b: prev.get(b, source) for b in got})
        m["mixed"] = mixed
        m["available"] = compute_available(m)
    return got
