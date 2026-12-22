import type { AuthState } from './auth';
import { FRESH_MS } from './cache';
import { withLang } from './i18n';

/** Ключ памяти для запроса со входом: ответы разных пользователей не смешиваются. null — ещё не знаем, кто это. */
export function authedKey(auth: AuthState, path: string): string | null {
  if (auth.status === 'loading') return null;
  return `auth:${auth.status === 'user' ? auth.user?.id ?? 0 : auth.status}:${withLang(path)}`;
}

/*
 * Запрос со входом, отправленный заранее (заставка). Берётся один раз и только свежим (FRESH_MS):
 * дальше хуки, как и раньше, всегда идут в сеть — свой прогноз и рейтинг не должны отставать.
 */
let warm: { key: string; at: number; run: Promise<unknown> } | null = null;

export function putWarm(key: string, run: Promise<unknown>, now: number = Date.now()): void {
  warm = { key, run, at: now };
}

export function takeWarm<T>(key: string, now: number = Date.now()): Promise<T> | null {
  if (!warm || warm.key !== key) return null;
  const w = warm;
  warm = null;
  return now - w.at < FRESH_MS ? (w.run as Promise<T>) : null;
}
