/**
 * Память ответов API на время жизни вкладки. Сервер отвечает за миллисекунды, но каждый запрос — это
 * 0,1–0,5 с сети, и раньше экран при каждом открытии начинал со скелета. Теперь хуки данных
 * (usePoll, useApiResource, useMatch, useAuthedGet) сразу показывают последний известный ответ
 * и перечитывают его в фоне — как обычно, своим запросом.
 *
 *  — cached(key, run): общий полёт (одинаковые запросы не дублируются) и «только что получено»
 *    (ответ моложе FRESH_MS не перезапрашивается: прогрев на заставке, два блока с одним адресом);
 *  — prefetch(key, run): загрузить заранее (заставка, нажатие на матч) — хук потом возьмёт готовое.
 *
 * Только память: без localStorage, вкладку закрыли — всё забыто. Ключ — адрес запроса (с языком);
 * для запросов со входом хук добавляет к ключу пользователя.
 */

export interface CacheHit<T> {
  data: T;
  /** когда ответ получен (Date.now()) */
  at: number;
}

/** ответ моложе — не перезапрашиваем: меньше самого частого опроса (лайв — 10 с) */
export const FRESH_MS = 5000;
const MAX_ENTRIES = 80;

const mem = new Map<string, CacheHit<unknown>>();
const flying = new Map<string, Promise<unknown>>();

export function cacheGet<T>(key: string): CacheHit<T> | null {
  return (mem.get(key) as CacheHit<T> | undefined) ?? null;
}

export function cachePut<T>(key: string, data: T, at: number = Date.now()): void {
  mem.delete(key); // свежая запись — в конец: вытесняем давно не обновлявшиеся
  mem.set(key, { data, at });
  if (mem.size > MAX_ENTRIES) mem.delete(mem.keys().next().value as string);
}

/** Забыть всё (выход из аккаунта, тесты). */
export function cacheClear(): void {
  mem.clear();
  flying.clear();
}

/**
 * Выполнить запрос через память. fresh — сколько миллисекунд готовый ответ считается свежим
 * (0 — всегда идти в сеть: опрос, «Повторить» после ошибки). Чужой полёт с тем же ключом не дублируем;
 * если он упал — пробуем сами. Отмена (AbortSignal) — забота вызывающего: общий полёт не обрывается.
 */
export async function cached<T>(key: string, run: () => Promise<T>, fresh: number = FRESH_MS, now: () => number = Date.now): Promise<T> {
  const hit = mem.get(key);
  if (hit && fresh > 0 && now() - hit.at < fresh) return hit.data as T;
  const other = flying.get(key) as Promise<T> | undefined;
  if (other) {
    try {
      return await other;
    } catch {
      /* чужой запрос не удался — ниже свой */
    }
  }
  const mine = run();
  flying.set(key, mine);
  try {
    const data = await mine;
    cachePut(key, data, now());
    return data;
  } finally {
    if (flying.get(key) === mine) flying.delete(key);
  }
}

/** Загрузить заранее; ошибку глотаем — экран сам запросит и покажет её как обычно. */
export function prefetch<T>(key: string, run: () => Promise<T>): void {
  if (flying.has(key)) return;
  void cached(key, run).catch(() => undefined);
}
