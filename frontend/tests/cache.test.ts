// Память ответов API (lib/cache), прогрев (lib/prefetch) и матч: шапка из календаря, частый опрос pending.
import test from 'node:test';
import assert from 'node:assert/strict';
import { FRESH_MS, cacheClear, cacheGet, cachePut, cached, prefetch } from '../src/lib/cache.ts';
import { loadMatch, matchFromFixture, matchUrl, pollDelay, prefetchMatch, shouldPoll, LIVE_POLL_MS } from '../src/api/match.ts';
import { IDLE_PATHS, matchIdOf, screenPaths } from '../src/lib/prefetch.ts';

const FIXTURE = {
  id: 1000025098,
  kickoff: '2026-12-16T00:00:00Z',
  tournament: { id: 138, name: 'Copa del Rey', round: '16th Finals', logo: null },
  home: { id: 189689, name: 'Real Ávila', score: null },
  away: { id: 8633, name: 'Real Madrid', score: null },
  status: { state: 'scheduled', live: false, finished: false, minute: null, added: null },
};

const reply = (status: number, body: unknown) => {
  let calls = 0;
  const f = async () => {
    calls += 1;
    return { ok: status >= 200 && status < 300, status, json: async () => body };
  };
  return Object.assign(f, { calls: () => calls });
};

test('cached: свежий ответ не перезапрашивается, fresh=0 — всегда в сеть', async () => {
  cacheClear();
  let n = 0;
  let clock = 1000;
  const run = async () => ++n;
  assert.equal(await cached('k', run, FRESH_MS, () => clock), 1);
  clock += FRESH_MS - 1;
  assert.equal(await cached('k', run, FRESH_MS, () => clock), 1);
  assert.equal(await cached('k', run, 0, () => clock), 2); // опрос
  clock += FRESH_MS;
  assert.equal(await cached('k', run, FRESH_MS, () => clock), 3); // устарел
  assert.deepEqual(cacheGet('k'), { data: 3, at: clock });
});

test('cached: одинаковые запросы в полёте не дублируются; упавший чужой — повторяем сами', async () => {
  cacheClear();
  let n = 0;
  let open!: (v: string) => void;
  const slow = () => {
    n += 1;
    return new Promise<string>((r) => (open = r));
  };
  const a = cached('k', slow, 0);
  const b = cached('k', slow, 0);
  open('x');
  assert.deepEqual(await Promise.all([a, b]), ['x', 'x']);
  assert.equal(n, 1);

  const bad = cached('z', async () => Promise.reject(new Error('сеть')), 0);
  const mine = cached('z', async () => 'сам', 0);
  await assert.rejects(bad);
  assert.equal(await mine, 'сам');
  assert.equal(cacheGet('z')?.data, 'сам');
});

test('cached: ошибка не затирает прошлый ответ; prefetch ошибку глотает', async () => {
  cacheClear();
  cachePut('k', 'старый', 1);
  await assert.rejects(cached('k', async () => Promise.reject(new Error('сеть')), 0));
  assert.equal(cacheGet('k')?.data, 'старый');
  prefetch('p', async () => Promise.reject(new Error('сеть')));
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(cacheGet('p'), null);
});

test('память не растёт без конца: давние записи вытесняются', () => {
  cacheClear();
  for (let i = 0; i < 200; i++) cachePut(`k${i}`, i);
  assert.equal(cacheGet('k0'), null);
  assert.equal(cacheGet('k199')?.data, 199);
});

test('matchFromFixture: шапка из календаря — pending + seed, блоки пустые', () => {
  const m = matchFromFixture(FIXTURE)!;
  assert.equal(m.pending, true);
  assert.equal(m.seed, true);
  assert.equal(m.home.name, 'Real Ávila');
  assert.deepEqual([m.events, m.shots, m.available, m.lineups, m.stats], [[], [], [], null, null]);
  assert.equal(shouldPoll(m), true);
  assert.equal(matchFromFixture({ id: 1 }), null);
});

test('pollDelay: pending переспрашиваем сразу и часто, потом как лайв', () => {
  const pending = matchFromFixture(FIXTURE)!;
  const delays = [0, 1, 2, 3, 4, 5, 6, 20].map((i) => pollDelay(pending, i));
  assert.deepEqual(delays, [700, 1000, 1500, 2000, 3000, 5000, LIVE_POLL_MS, LIVE_POLL_MS]);
  assert.ok(delays.slice(0, 3).reduce((a, b) => a + b) < 4000); // три попытки за первые секунды, не одна через 10 с
  assert.equal(pollDelay({ ...pending, pending: false }, 0), LIVE_POLL_MS);
});

test('loadMatch: удачный ответ в памяти, 404/503 — нет; prefetchMatch отдаёт ответ экрану', async () => {
  cacheClear();
  const full = { ...FIXTURE, events: [], shots: [], momentum: [], available: ['venue'] };
  const ok = reply(200, full);
  prefetchMatch(1000025098, ok);
  const r = await loadMatch(1000025098, undefined, undefined, ok);
  assert.equal(r.kind, 'ok');
  assert.equal(ok.calls(), 1); // экран взял ответ прогрева, второго запроса нет
  assert.equal(cacheGet<{ id: number }>(matchUrl(1000025098))?.data.id, 1000025098);
  await loadMatch(1000025098, undefined, 0, ok); // опрос — всегда в сеть
  assert.equal(ok.calls(), 2);

  assert.deepEqual(await loadMatch(5, undefined, 0, reply(404, {})), { kind: 'not_found' });
  assert.deepEqual(await loadMatch(5, undefined, 0, reply(503, {})), { kind: 'unavailable' });
  assert.equal(cacheGet(matchUrl(5)), null);
});

test('прогрев: адреса первого экрана и вкладок меню', () => {
  assert.deepEqual(screenPaths('/', false), ['/api/home', '/api/fixtures', '/api/news?limit=3']);
  assert.ok(screenPaths('/', true).includes('/api/tables'));
  assert.deepEqual(screenPaths('/matches', false), ['/api/fixtures', '/api/tables']);
  assert.deepEqual(screenPaths('/match/6106243/stats', false), ['/api/fixtures']);
  assert.deepEqual(screenPaths('/profile', false), []);
  assert.equal(matchIdOf('/match/6106243/stats'), '6106243');
  assert.equal(matchIdOf('/matches'), null);
  assert.ok(IDLE_PATHS.includes('/api/team'));
});

test('pendingDelay: первые повторы частые, дальше обычный шаг; не длиннее шага', async () => {
  const { pendingDelay } = await import('../src/lib/retry.ts');
  assert.deepEqual([1, 2, 3, 4, 10].map((n) => pendingDelay(n, 3000)), [600, 1000, 1500, 3000, 3000]);
  assert.deepEqual([1, 2, 3, 4].map((n) => pendingDelay(n, 1000)), [600, 1000, 1000, 1000]);
});
