// Набор интерфейсных компонентов стиля A («Ночной Бернабеу»).
// Пропсы — чистые данные, без привязки к ответам API.
import './ui.css';
import './motion.css';

export * from './base';
export * from './images';
export * from './match';
export * from './stats';
export * from './media';
export * from './playerLink';
export * from './flip';
export * from './countUp';
export * from './reveal';
export {
  formatKickoff,
  formatKickoffShort,
  formatTimeOrTbd,
  tbdOf,
  tbdText,
  type Tbd,
  formatTime,
  formatDayShort,
  formatWeekdayShort,
  formatMinute,
  plural,
  type DateInput,
} from './format';
