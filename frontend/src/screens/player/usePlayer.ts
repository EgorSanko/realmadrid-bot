import { useCallback, useEffect, useState } from 'react';
import { ApiError, getJson } from '../../lib/apiResource';
import { cacheGet, cachePut } from '../../lib/cache';
import { withLang } from '../../lib/i18n';
import { pendingDelay } from '../../lib/retry';
import type { ApiPlayer } from './playerData';

export type PlayerState =
  | { kind: 'loading' }
  | { kind: 'pending'; attempt: number }
  | { kind: 'ok'; player: ApiPlayer }
  | { kind: 'not_found' }
  | { kind: 'error'; unavailable: boolean };

const RETRY_MS = 3000;
// ~2 минуты ожидания: дальше честно показываем ошибку (сборщик не успел или источник молчит)
const MAX_PENDING = 40;

const known = (url: string): PlayerState => {
  const hit = cacheGet<ApiPlayer>(withLang(url));
  return hit ? { kind: 'ok', player: hit.data } : { kind: 'loading' };
};

/**
 * /api/player/{id}: pending → повторы (сначала частые, потом раз в 3 с); 404 → «не найден»;
 * 503 / сеть → ошибка с «Повторить». Карточку, которую уже открывали, показываем сразу (lib/cache).
 */
export function usePlayer(id: string): { state: PlayerState; reload: () => void } {
  const url = `/api/player/${encodeURIComponent(id)}`;
  const [state, setState] = useState<PlayerState>(() => known(url));
  const [run, setRun] = useState(0);

  useEffect(() => {
    let timer = 0;
    let attempt = 0;
    const ctl = new AbortController();
    const first = known(url);
    setState(first);
    const load = () => {
      getJson<ApiPlayer>(url, ctl.signal)
        .then((p) => {
          if (ctl.signal.aborted) return;
          if (p.pending) {
            attempt += 1;
            if (attempt > MAX_PENDING) {
              setState({ kind: 'error', unavailable: true });
              return;
            }
            setState({ kind: 'pending', attempt });
            timer = window.setTimeout(load, pendingDelay(attempt, RETRY_MS));
            return;
          }
          cachePut(withLang(url), p);
          setState({ kind: 'ok', player: p });
        })
        .catch((e: Error) => {
          if (ctl.signal.aborted) return;
          if (e instanceof ApiError && e.status === 404) setState({ kind: 'not_found' });
          // карточка из памяти уже показана — сбой фонового перечитывания её не стирает
          else if (first.kind !== 'ok') setState({ kind: 'error', unavailable: e instanceof ApiError && e.status === 503 });
        });
    };
    load();
    return () => {
      ctl.abort();
      window.clearTimeout(timer);
    };
  }, [url, run]);

  const reload = useCallback(() => setRun((r) => r + 1), []);
  return { state, reload };
}
