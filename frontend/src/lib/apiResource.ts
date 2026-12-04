import { useCallback, useEffect, useState } from 'react';
import { cacheGet, cached } from './cache';
import { t, withLang } from './i18n';
import { useRefreshBump } from './refresh';

/**
 * Чтение снимка нашего API (/api/*). Клиент ходит только на свой сервер, по относительным путям.
 * 503 `no_data` — сборщик ещё не получил данные: показываем как ошибку с понятным текстом.
 */
export class ApiError extends Error {
  status: number;
  noData: boolean;
  constructor(status: number, noData: boolean, message: string) {
    super(message);
    this.status = status;
    this.noData = noData;
  }
}

export interface SnapshotMeta {
  source: string | null;
  updated_at: string | null;
  age_s: number | null;
  stale: boolean;
  available: string[];
}

export async function getJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const r = await fetch(withLang(url), { signal, headers: { Accept: 'application/json' } });
  let body: unknown = null;
  try {
    body = await r.json();
  } catch {
    /* не JSON — ниже ошибка по статусу */
  }
  if (!r.ok) {
    const err = (body as { error?: string } | null)?.error;
    throw new ApiError(r.status, err === 'no_data', err ?? `HTTP ${r.status}`);
  }
  return body as T;
}

export interface Resource<T> {
  data: T | null;
  error: ApiError | Error | null;
  loading: boolean;
  reload: () => void;
}

/**
 * Загрузить один раз при монтировании; reload — повторить (кнопка в ErrorState).
 * Экран открыли повторно — прошлый ответ из памяти (lib/cache) показываем сразу, без скелета,
 * и перечитываем в фоне; «Повторить» и pull-to-refresh всегда идут в сеть.
 */
export function useApiResource<T>(url: string): Resource<T> {
  const [state, setState] = useState<{ data: T | null; error: Error | null; loading: boolean }>(() => {
    const hit = cacheGet<T>(withLang(url));
    return { data: hit?.data ?? null, error: null, loading: !hit };
  });
  const [attempt, setAttempt] = useState(0);
  const reload = useCallback(() => setAttempt((a) => a + 1), []);
  const settle = useRefreshBump(reload);

  useEffect(() => {
    const ctl = new AbortController();
    const key = withLang(url);
    const hit = cacheGet<T>(key);
    setState((s) => (hit ? { data: hit.data, error: null, loading: false } : { ...s, loading: true, error: null }));
    cached<T>(key, () => getJson<T>(url, ctl.signal), attempt ? 0 : undefined)
      .then((data) => {
        if (!ctl.signal.aborted) setState({ data, error: null, loading: false });
      })
      .catch((error: Error) => {
        if (ctl.signal.aborted) return;
        setState((s) => ({ data: s.data, error, loading: false }));
      })
      .finally(() => {
        if (!ctl.signal.aborted) settle();
      });
    return () => ctl.abort();
  }, [url, attempt, settle]);

  return { ...state, reload };
}

/** Текст ошибки для ErrorState. */
export function errorText(e: Error | null): string {
  if (e instanceof ApiError && e.noData) return t('Данные ещё собираются — загляни через пару минут');
  return t('Проверь соединение и попробуй ещё раз');
}
