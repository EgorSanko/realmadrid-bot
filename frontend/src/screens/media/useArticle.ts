import { useCallback, useEffect, useState } from 'react';
import { ApiError, getJson } from '../../lib/apiResource';
import { cacheGet, cachePut } from '../../lib/cache';
import { withLang } from '../../lib/i18n';
import { pendingDelay } from '../../lib/retry';
import type { ArticleData } from './mediaData';

export type ArticleState =
  | { kind: 'loading' }
  | { kind: 'pending'; data: ArticleData }
  | { kind: 'ok'; data: ArticleData }
  | { kind: 'not_found' }
  | { kind: 'error' };

const RETRY_MS = 2000;
// ~1 минута: дальше показываем то, что есть (лид и ссылку на источник), а не вечное «загружаем»
const MAX_PENDING = 30;

const known = (url: string): ArticleState => {
  const hit = cacheGet<ArticleData>(withLang(url));
  return hit ? { kind: 'ok', data: hit.data } : { kind: 'loading' };
};

/**
 * /api/news/{aid}: pending → повторы (сначала частые, потом раз в 2 с); 404 → «не найдена»;
 * сеть / 503 → ошибка с «Повторить». Новость, которую уже открывали, показываем сразу (lib/cache).
 */
export function useArticle(aid: string): { state: ArticleState; reload: () => void } {
  const url = `/api/news/${encodeURIComponent(aid)}`;
  const [state, setState] = useState<ArticleState>(() => known(url));
  const [run, setRun] = useState(0);

  useEffect(() => {
    let timer = 0;
    let attempt = 0;
    const ctl = new AbortController();
    const first = known(url);
    setState(first);
    const load = () => {
      getJson<ArticleData>(url, ctl.signal)
        .then((d) => {
          if (ctl.signal.aborted) return;
          if (d.pending) {
            attempt += 1;
            if (attempt > MAX_PENDING) {
              setState({ kind: 'ok', data: { ...d, pending: false, reason: 'unavailable' } });
              return;
            }
            setState({ kind: 'pending', data: d });
            timer = window.setTimeout(load, pendingDelay(attempt, RETRY_MS));
            return;
          }
          cachePut(withLang(url), d);
          setState({ kind: 'ok', data: d });
        })
        .catch((e: Error) => {
          if (ctl.signal.aborted) return;
          if (e instanceof ApiError && e.status === 404) setState({ kind: 'not_found' });
          // новость из памяти уже показана — сбой фонового перечитывания её не стирает
          else if (first.kind !== 'ok') setState({ kind: 'error' });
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
