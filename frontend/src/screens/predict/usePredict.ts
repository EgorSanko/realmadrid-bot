import { useCallback, useEffect, useRef, useState } from 'react';
import { AuthFetchError, authFetch, useAuth } from '../../lib/auth';
import { cacheGet, cachePut } from '../../lib/cache';
import { useRefreshBump } from '../../lib/refresh';
import { authedKey, takeWarm } from '../../lib/warmAuthed';
import type { MatchesResponse, PredictionView } from '../../lib/predict';

export type Load<T> =
  | { kind: 'loading' }
  | { kind: 'ok'; data: T }
  | { kind: 'error'; status: number; code: string | null; message: string };

const LIVE_POLL_MS = 45_000;

/**
 * GET с входом (заголовки — lib/auth). Ждёт, пока станет ясно, вошёл ли пользователь, и перечитывает
 * при входе/выходе. Повторная загрузка не сбрасывает уже показанные данные.
 * Прошлый ответ этого пользователя по этому адресу (lib/cache) показываем сразу — экран и вкладки
 * рейтинга открываются без скелета; запрос всё равно уходит, свежий ответ заменяет показанный.
 */
export function useAuthedGet<T>(path: string | null, deps: unknown[] = []): [Load<T>, () => void, (f: (d: T) => T) => void] {
  const auth = useAuth();
  const key = path != null ? authedKey(auth, path) : null;
  const [state, setState] = useState<Load<T>>(() => {
    const hit = key ? cacheGet<T>(key) : null;
    return hit ? { kind: 'ok', data: hit.data } : { kind: 'loading' };
  });
  const [attempt, setAttempt] = useState(0);
  const reload = useCallback(() => setAttempt((a) => a + 1), []);
  const settle = useRefreshBump(reload);
  const keyRef = useRef(key);
  keyRef.current = key;
  useEffect(() => {
    if (key == null || path == null) return;
    const ctl = new AbortController();
    // другой адрес (вкладка рейтинга, лига) — что знаем о нём, показываем сразу
    const hit = cacheGet<T>(key);
    if (hit) setState({ kind: 'ok', data: hit.data });
    const load = () => authFetch<T>(path, { signal: ctl.signal });
    // запрос, ушедший ещё на заставке (главная), — не повторяем; не удался — обычный
    (takeWarm<T>(key)?.catch(load) ?? load())
      .then((data) => {
        cachePut(key, data);
        // заранее отправленный запрос не отменяется: пока он летел, пользователь мог войти или выйти
        if (ctl.signal.aborted) return;
        setState({ kind: 'ok', data });
      })
      .catch((e: Error) => {
        if (ctl.signal.aborted) return;
        const fe = e instanceof AuthFetchError ? e : null;
        setState((s) =>
          s.kind === 'ok' && fe?.status === 0 ? s : { kind: 'error', status: fe?.status ?? 0, code: fe?.code ?? null, message: e.message },
        );
      })
      .finally(() => {
        if (!ctl.signal.aborted) settle();
      });
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, attempt, ...deps]);
  const patch = useCallback(
    (f: (d: T) => T) =>
      setState((s) => {
        if (s.kind !== 'ok') return s;
        const data = f(s.data);
        // правка на месте (свой прогноз) — и в память, иначе при возврате на экран мелькнёт старое
        if (keyRef.current) cachePut(keyRef.current, data);
        return { kind: 'ok', data };
      }),
    [],
  );
  return [state, reload, patch];
}

/** /api/predict/matches: ближайший матч и последние сыгранные; пока матч идёт — перечитываем раз в 45 с. */
export function usePredictMatches() {
  const [state, reload, patch] = useAuthedGet<MatchesResponse>('/api/predict/matches');
  const live = state.kind === 'ok' && state.data.next?.status === 'live';
  const reloadRef = useRef(reload);
  reloadRef.current = reload;
  useEffect(() => {
    if (!live) return;
    // пока вкладка скрыта — не опрашиваем, при возврате — сразу (как lib/usePoll)
    const tick = () => {
      if (document.visibilityState === 'visible') reloadRef.current();
    };
    const t = window.setInterval(tick, LIVE_POLL_MS);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(t);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [live]);
  const setMyPrediction = useCallback(
    (p: PredictionView) => patch((d) => (d.next ? { ...d, next: { ...d.next, my_prediction: p } } : d)),
    [patch],
  );
  return { state, reload, setMyPrediction };
}
