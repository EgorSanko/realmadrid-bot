// «Время уточняется»: источник отдаёт kickoff-заглушку (00:00 UTC = «03:00 МСК») и флаги time_tbd / date_tbd.
// Час из заглушки не показываем и не отсчитываем — нигде: главная, календарь, шапка матча, прогнозы.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applyLang } from '../src/lib/i18n.ts';
import en from '../src/i18n/en/index.ts';
import type { ApiFixture, ApiHome } from '../src/lib/api.ts';
import { heroOf, homePollMs, splitFixtures } from '../src/lib/mapMatches.ts';
import { matchFromFixture, shouldPoll } from '../src/api/match.ts';
import { headerView } from '../src/screens/match/view.ts';
import { formatKickoff, formatKickoffShort, formatTimeOrTbd, tbdOf } from '../src/ui/format.ts';

const KO = '2026-12-16T00:00:00Z'; // заглушка: по Москве это 03:00
const COPA: ApiFixture = {
  id: 1000025098,
  kickoff: KO,
  time_tbd: true,
  date_tbd: false,
  tournament: { id: 138, name: 'Copa del Rey', round: '16th Finals', logo: null },
  home: { id: 189689, name: 'Real Ávila', score: null },
  away: { id: 8633, name: 'Real Madrid', score: null },
  status: { state: 'scheduled', live: false, finished: false, minute: null, added: null },
  is_home: false,
};
const BEFORE = Date.parse('2026-12-10T12:00:00Z');

test('tbdOf: флаги API → что уточняется; старый ответ без флагов — время назначено', () => {
  assert.equal(tbdOf(COPA), 'time');
  assert.equal(tbdOf({ time_tbd: false, date_tbd: true }), 'date');
  assert.equal(tbdOf({ time_tbd: true, date_tbd: true }), 'date');
  assert.equal(tbdOf({}), null);
  assert.equal(tbdOf(null), null);
});

test('формат: день без часа и «время уточняется» / «дата уточняется»; обычный матч — как раньше', () => {
  assert.equal(formatKickoff(KO, 'time'), 'Ср, 16 декабря · время уточняется');
  assert.equal(formatKickoff(KO, 'date'), 'Ср, 16 декабря · дата уточняется');
  assert.equal(formatKickoffShort(KO, 'time'), 'Ср, 16 дек · время уточняется');
  assert.equal(formatTimeOrTbd(KO, 'time'), 'уточн.');
  assert.equal(formatKickoff(KO), 'Ср, 16 декабря · 03:00 МСК');
  assert.equal(formatKickoffShort(KO), 'Ср, 16 дек · 03:00 МСК');
  assert.equal(formatTimeOrTbd(KO), '03:00');
  for (const s of [formatKickoff(KO, 'time'), formatKickoffShort(KO, 'date'), formatTimeOrTbd(KO, 'time')]) assert.ok(!s.includes('03:00'));
});

test('формат по-английски: time TBC / date TBC / TBC', () => {
  applyLang('en', en);
  try {
    assert.equal(formatKickoff(KO, 'time'), 'Wed, 16 December · time TBC');
    assert.equal(formatKickoffShort(KO, 'date'), 'Wed, 16 Dec · date TBC');
    assert.equal(formatTimeOrTbd(KO, 'time'), 'TBC');
  } finally {
    applyLang('ru');
  }
});

test('главная: карточка ближайшего матча помечена tbd, частого опроса «вот-вот начнётся» по заглушке нет', () => {
  const home = { next: COPA, last: null, form: [] } as unknown as ApiHome;
  assert.equal(heroOf(home, BEFORE)!.tbd, 'time');
  assert.equal(heroOf({ ...home, next: { ...COPA, time_tbd: false } } as ApiHome, BEFORE)!.tbd, null);
  const atStub = Date.parse(KO) + 60_000;
  assert.equal(homePollMs(home, atStub), 30_000);
  assert.equal(homePollMs({ ...home, next: { ...COPA, time_tbd: false } } as ApiHome, atStub), 10_000);
  // матч всё-таки начался — флаг уже ничего не значит
  const live = { ...COPA, status: { ...COPA.status, state: 'live' as const, live: true, minute: 3 } };
  assert.equal(heroOf({ ...home, next: live } as ApiHome, atStub)!.tbd, null);
  assert.equal(homePollMs({ ...home, next: live } as ApiHome, atStub), 10_000);
});

test('календарь: строка без назначенного часа несёт tbd, обычная — нет', () => {
  const usual: ApiFixture = { ...COPA, id: 5, kickoff: '2026-12-13T20:00:00Z', time_tbd: false };
  const dateTbd: ApiFixture = { ...COPA, id: 6, kickoff: '2027-01-03T14:00:00Z', time_tbd: false, date_tbd: true };
  const old = { ...COPA, id: 7, kickoff: '2027-02-03T19:00:00Z' } as ApiFixture;
  delete old.time_tbd;
  delete old.date_tbd;
  const up = splitFixtures([COPA, usual, dateTbd, old], 'all').upcoming;
  assert.deepEqual(up.map((m) => [m.id, m.tbd]), [[5, null], [1000025098, 'time'], [6, 'date'], [7, null]]);
});

test('шапка матча: «Ср, 16 дек · время уточняется», отсчёта нет; опрос по заглушке не включается', () => {
  const m = { ...matchFromFixture(COPA)!, pending: false, seed: false };
  const h = headerView(m, BEFORE);
  assert.equal(h.phase, 'scheduled');
  assert.equal(h.statusText, 'Ср, 16 дек · время уточняется');
  assert.equal(h.countdown, false);
  assert.equal(shouldPoll(m, Date.parse(KO) + 60_000), false);
  // час назначили — обычная шапка с отсчётом и опросом после начала
  const named = { ...m, time_tbd: false, kickoff: '2026-12-16T20:00:00Z' };
  const h2 = headerView(named, BEFORE);
  assert.equal(h2.statusText, undefined);
  assert.equal(h2.countdown, true);
  assert.equal(shouldPoll(named, Date.parse('2026-12-16T20:01:00Z')), true);
  assert.equal(headerView({ ...m, time_tbd: false, date_tbd: true }, BEFORE).statusText, 'Ср, 16 дек · дата уточняется');
});

test('словарь: новые строки переведены', () => {
  for (const k of ['время уточняется', 'дата уточняется', 'уточн.', 'приём до начала матча']) assert.ok(en[k], k);
});
