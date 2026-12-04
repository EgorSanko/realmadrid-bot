import { useCallback, useEffect, useRef, useState } from 'react';
import { loadMatch, matchFingerprint, matchFromFixture, matchUrl, pollDelay, shouldPoll, type ApiMatch, type MatchResult } from '../../api/match';
import { cacheGet } from '../../lib/cache';
import { withLang } from '../../lib/i18n';
import { DEBUG_GOAL_DELAY, debugGoalMatch, debugGoalMode } from '../../dev/debugGoal';
import { onRefresh } from '../../lib/refresh';

export type MatchLoad =
  | { kind: 'loading' }
  | { kind: 'ok'; match: ApiMatch }
  | { kind: 'not_found' }
  | { kind: 'unavailable' }
  | { kind: 'error'; message: string };

/** 503 (сборщик ещё пуст) — сервер скоро оживёт, пробуем сами реже, чем в лайве */
const UNAVAILABLE_RETRY_MS = 15_000;

/**
 * Что показать до ответа сервера: прошлый ответ по этому матчу, иначе шапку из календаря
 * (/api/fixtures, /api/home уже в памяти — человек пришёл со списка матчей или с главной).
 */
export function knownMatch(id: string): ApiMatch | null {
  const hit = cacheGet<ApiMatch>(matchUrl(id));
  if (hit) return hit.data;
  const same = (f: { id?: unknown } | null | undefined) => f != null && String(f.id) === id;
  const fx = cacheGet<{ matches?: Array<{ id?: unknown }> }>(withLang('/api/fixtures'))?.data.matches?.find(same);
  const home = cacheGet<{ next?: { id?: unknown } | null; last?: { id?: unknown } | null }>(withLang('/api/home'))?.data;
  const f = fx ?? [home?.next, home?.last].find(same);
  return f ? matchFromFixture(f) : null;
}

const initial = (id: string): MatchLoad => {
  const m = knownMatch(id);
  return m ? { kind: 'ok', match: m } : { kind: 'loading' };
};

/**
 * Данные матча. Пока матч идёт (или ответ pending) — опрос (раз в 10 с; pending — чаще, pollDelay)
 * и сразу при возврате на вкладку; пока вкладка скрыта — не опрашиваем. Вне лайва — один запрос.
 * Ошибка сети во время опроса не стирает уже показанные данные.
 * До ответа показываем, что уже знаем (knownMatch): прошлый ответ или шапку из календаря.
 */
export function useMatch(id: string): { state: MatchLoad; reload: () => void } {
  const [state, setState] = useState<MatchLoad>(() => initial(id));
  const last = useRef<{ fp: string; match: ApiMatch } | null>(null);
  const ctrl = useRef<AbortController | null>(null);
  const timer = useRef(0);
  const loadRef = useRef<() => void>(() => {});

  useEffect(() => {
    let alive = true;
    let pendingTries = 0;
    const known = knownMatch(id);
    last.current = known ? { fp: matchFingerprint(known), match: known } : null;
    setState(known ? { kind: 'ok', match: known } : { kind: 'loading' });

    const schedule = (ms: number) => {
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => {
        // скрытая вкладка: ждём visibilitychange
        if (document.visibilityState === 'visible') void load();
      }, ms);
    };

    const apply = (r: MatchResult) => {
      if (r.kind === 'ok') {
        const fp = matchFingerprint(r.match);
        if (fp !== last.current?.fp) {
          last.current = { fp, match: r.match };
          setState({ kind: 'ok', match: r.match });
        }
        if (shouldPoll(r.match)) schedule(pollDelay(r.match, pendingTries));
        pendingTries = r.match.pending ? pendingTries + 1 : 0;
        return;
      }
      // шапка из календаря, а сервер матча не знает (404) или ещё пуст (503) — показываем это, а не вечный скелет
      if (last.current?.match.seed && (r.kind === 'not_found' || r.kind === 'unavailable')) last.current = null;
      // уже есть данные — ошибку опроса не показываем, просто пробуем снова
      if (last.current) {
        if (shouldPoll(last.current.match)) schedule(pollDelay(last.current.match, pendingTries++));
        return;
      }
      setState(r);
      if (r.kind === 'unavailable') schedule(UNAVAILABLE_RETRY_MS);
    };

    // first — открытие экрана: берём ответ запроса, ушедшего по нажатию на карточку (prefetchMatch);
    // опрос, «Повторить», возврат на вкладку — всегда в сеть
    const load = async (first = false) => {
      ctrl.current?.abort();
      const c = new AbortController();
      ctrl.current = c;
      try {
        let r = await loadMatch(id, c.signal, first ? undefined : 0);
        // dev: ?debugGoal=1 — симуляция гола (в прод-сборку не попадает)
        if (import.meta.env.DEV && r.kind === 'ok') r = { kind: 'ok', match: debugGoalMatch(r.match) };
        if (alive && !c.signal.aborted) apply(r);
      } catch (e) {
        if ((e as Error).name !== 'AbortError' && alive) apply({ kind: 'error', message: String(e) });
      }
    };
    loadRef.current = () => {
      if (!last.current) setState({ kind: 'loading' });
      void load();
    };

    const onVisible = () => {
      if (document.visibilityState !== 'visible') return;
      const m = last.current?.match ?? null;
      // лайв — сразу свежие данные; первая загрузка не удалась — пробуем снова
      if (shouldPoll(m) || !m) void load();
    };

    void load(true);
    document.addEventListener('visibilitychange', onVisible);
    const off = onRefresh(() => load());
    let dbg = 0;
    if (import.meta.env.DEV && debugGoalMode()) dbg = window.setTimeout(() => alive && void load(), DEBUG_GOAL_DELAY + 100);
    return () => {
      alive = false;
      off();
      window.clearTimeout(dbg);
      window.clearTimeout(timer.current);
      ctrl.current?.abort();
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [id]);

  const reload = useCallback(() => loadRef.current(), []);
  return { state, reload };
}
