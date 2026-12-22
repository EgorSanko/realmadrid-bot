import { authFetch, getAuth } from '../../lib/auth';
import { cachePut } from '../../lib/cache';
import { preloadable } from '../../lib/preloadable';
import { authedKey, putWarm } from '../../lib/warmAuthed';

/** Блок «Твой прогноз» на главной — ленивый чанк (общий для телефона и компьютера). */
export const HomePredict = preloadable(() => import('./HomePredict'));

const MATCHES = '/api/predict/matches';

/**
 * Пока играет заставка: чанк блока и его данные. Без этого оба запроса уходили после неё, блок вставал
 * на место скелета последним и сдвигал главную вниз. Данные зависят от входа — ждём, кто пользователь.
 */
export function warmHomePredict(authReady: Promise<unknown>): void {
  void HomePredict.preload().catch(() => undefined);
  void authReady
    .then(() => {
      const key = authedKey(getAuth(), MATCHES);
      if (!key) return;
      const run = authFetch<unknown>(MATCHES).then((d) => {
        cachePut(key, d);
        return d;
      });
      putWarm(key, run);
      return run;
    })
    .catch(() => undefined);
}
