/**
 * Прогрев данных: запросы уходят раньше, чем экран их попросит, ответы ждут в памяти (lib/cache).
 *
 *  — на старте (boot.tsx): пока играет заставка (~2,3 с) и собирается первый экран — данные этого экрана;
 *  — после первой отрисовки, в простое (App.tsx): данные вкладок меню — первое нажатие без скелета;
 *  — по нажатию мышью на карточку матча (App.tsx): запрос уходит на pointerdown, не после перехода
 *    (на телефоне так не делаем: касание — это чаще прокрутка списка, а не переход).
 *
 * Адреса — ровно те, что запрашивают экраны: ключ памяти — адрес.
 */
import { prefetchMatch } from '../api/match';
import { fetchApi } from './api';
import { cacheGet, prefetch } from './cache';
import { withLang } from './i18n';

const HOME = '/api/home';
const FIXTURES = '/api/fixtures';
const TABLES = '/api/tables';
const TEAM = '/api/team';
const NEWS = '/api/news?limit=50';
const VIDEOS = '/api/videos?limit=30';

/** Что запросит экран по этому адресу (без входа). Матч — отдельно: у него своя форма ответа. */
export function screenPaths(pathname: string, desktop: boolean): string[] {
  if (pathname === '/') {
    return desktop ? [HOME, FIXTURES, TABLES, '/api/news?limit=30', VIDEOS] : [HOME, FIXTURES, '/api/news?limit=3'];
  }
  if (pathname.startsWith('/matches')) return [FIXTURES, TABLES];
  if (pathname.startsWith('/team')) return [TEAM];
  if (pathname.startsWith('/media')) return [NEWS, VIDEOS];
  // шапка матча собирается из календаря, пока идёт запрос самого матча
  if (matchIdOf(pathname)) return [FIXTURES];
  return [];
}

/** id из адреса экрана матча (/match/123, /match/123/stats), иначе null. */
export function matchIdOf(pathname: string): string | null {
  return /^\/match\/([^/?#]+)/.exec(pathname)?.[1] ?? null;
}

/** Данные вкладок меню — в простое после первой отрисовки. */
export const IDLE_PATHS = [FIXTURES, TABLES, TEAM, NEWS, VIDEOS];

/** Запросить то, чего в памяти ещё нет (что есть — экран сам перечитает при открытии). */
export function warm(paths: string[]): void {
  for (const p of paths) {
    const key = withLang(p);
    if (!cacheGet(key)) prefetch(key, () => fetchApi(p));
  }
}

/** Старт приложения: данные первого экрана — параллельно с заставкой и загрузкой кода экрана. */
export function bootPrefetch(pathname: string, desktop: boolean): void {
  warm(screenPaths(pathname, desktop));
  const id = matchIdOf(pathname);
  if (id) prefetchMatch(decodeURIComponent(id));
}
