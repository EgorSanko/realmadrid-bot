/** Время и тексты для интерфейса. Всё время показываем по Москве; язык — lib/i18n (RU / EN). */

import { isEn, pluralEn, t } from '../lib/i18n';

export type DateInput = Date | string | number;

export const MSK_TZ = 'Europe/Moscow';

export function toMs(d: DateInput): number {
  return d instanceof Date ? d.getTime() : typeof d === 'number' ? d : Date.parse(d);
}

const MONTH_SHORT = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
const MONTH_LONG = [
  'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
  'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря',
];
const WEEKDAY = ['Вс', 'Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];
const MONTH_EN = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const MONTH_LONG_EN = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
];
const monthShort = (m: number) => (isEn() ? MONTH_EN : MONTH_SHORT)[m];
const monthLong = (m: number) => (isEn() ? MONTH_LONG_EN : MONTH_LONG)[m];
const weekday = (w: number) => (isEn() ? WD_EN : WEEKDAY)[w];

interface MskParts {
  year: number;
  month: number; // 0..11
  day: number;
  weekday: number; // 0 = вс
  hh: string;
  mm: string;
}

// Москва живёт в UTC+3 без перехода на летнее время с 2014 года,
// но берём смещение из Intl, чтобы не зашивать его.
const partsFmt = new Intl.DateTimeFormat('en-GB', {
  timeZone: MSK_TZ,
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  weekday: 'short',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
});
const WD_EN = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

export function mskParts(d: DateInput): MskParts {
  const p: Record<string, string> = {};
  for (const x of partsFmt.formatToParts(new Date(toMs(d)))) p[x.type] = x.value;
  return {
    year: +p.year,
    month: +p.month - 1,
    day: +p.day,
    weekday: WD_EN.indexOf(p.weekday),
    hh: p.hour === '24' ? '00' : p.hour,
    mm: p.minute,
  };
}

/** «22:00» */
export function formatTime(d: DateInput): string {
  const p = mskParts(d);
  return `${p.hh}:${p.mm}`;
}

/** «14 окт» · «14 Oct» */
export function formatDayShort(d: DateInput): string {
  const p = mskParts(d);
  return `${p.day} ${monthShort(p.month)}`;
}

/** «Вс, 18 окт» · «Sun, 18 Oct» */
export function formatWeekdayShort(d: DateInput): string {
  const p = mskParts(d);
  return `${weekday(p.weekday)}, ${p.day} ${monthShort(p.month)}`;
}

/**
 * Час (или день) будущего матча ещё не назначен. Источник при этом всё равно отдаёт kickoff — заглушку
 * (00:00 UTC = «03:00 МСК» или предварительный день тура): час из неё показывать и отсчитывать нельзя.
 * 'time' — день известен, час нет; 'date' — и день предварительный.
 */
export type Tbd = 'time' | 'date' | null;

/** Флаги API (time_tbd / date_tbd в календаре, матче, прогнозах) → Tbd. У начавшихся и сыгранных — всегда null. */
export function tbdOf(x: { time_tbd?: boolean | null; date_tbd?: boolean | null } | null | undefined): Tbd {
  return x?.date_tbd ? 'date' : x?.time_tbd ? 'time' : null;
}

/** «время уточняется» / «дата уточняется» */
export function tbdText(tbd: Exclude<Tbd, null>): string {
  return tbd === 'date' ? t('дата уточняется') : t('время уточняется');
}

/** Для узкой колонки времени в списках: «уточн.» · «TBC» */
export function tbdShort(): string {
  return t('уточн.');
}

/** «Вс, 18 октября · 22:00 МСК» · «Sun, 18 October · 22:00 MSK»; час не назначен — «Ср, 16 декабря · время уточняется» */
export function formatKickoff(d: DateInput, tbd: Tbd = null): string {
  const p = mskParts(d);
  const day = `${weekday(p.weekday)}, ${p.day} ${monthLong(p.month)}`;
  return tbd ? `${day} · ${tbdText(tbd)}` : `${day} · ${p.hh}:${p.mm} ${isEn() ? 'MSK' : 'МСК'}`;
}

/** Короткая строка начала: «Вс, 18 окт · 22:00 МСК»; час не назначен — «Ср, 16 дек · время уточняется» */
export function formatKickoffShort(d: DateInput, tbd: Tbd = null): string {
  return tbd ? `${formatWeekdayShort(d)} · ${tbdText(tbd)}` : `${formatWeekdayShort(d)} · ${formatTime(d)} ${isEn() ? 'MSK' : 'МСК'}`;
}

/** Время для колонки списка: «22:00» или «уточн.» */
export function formatTimeOrTbd(d: DateInput, tbd: Tbd = null): string {
  return tbd ? tbdShort() : formatTime(d);
}

/** Название месяца: «октября» / «October» (для дат в тексте). */
export function monthName(m: number): string {
  return monthLong(m);
}

/** plural(5, ['день', 'дня', 'дней']) → «дней»; по-английски — из словаря: 'день|дня|дней' → 'day|days' */
export function plural(n: number, forms: [string, string, string]): string {
  const en = pluralEn(n, forms);
  if (en != null) return en;
  const a = Math.abs(n) % 100;
  const b = a % 10;
  if (a > 10 && a < 20) return forms[2];
  if (b > 1 && b < 5) return forms[1];
  if (b === 1) return forms[0];
  return forms[2];
}

/** «25′», «90+3′» */
export function formatMinute(minute: number, added?: number): string {
  return added ? `${minute}+${added}′` : `${minute}′`;
}

export function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' ');
}
