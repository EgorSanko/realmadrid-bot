import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './styles/fonts.css';
import './styles/tokens.css';
import './styles/app.css';
import './styles/desktop.css';
import { App } from './App';
import { telegramReady } from './telegram';
import { authHeaders, bootstrapAuth, telegramInitData } from './lib/auth';
import { bootPrefetch } from './lib/prefetch';
import { warmHomePredict } from './screens/predict/homePredictLazy';
import { isEn } from './lib/i18n';
import { initShell, isDesktop, isNativeApp } from './lib/shell';
import { detectPlatform, reportVisit } from './lib/visit';

/**
 * Шрифты — пока играет заставка: сам браузер просит файл, только когда им что-то нарисовано, то есть после неё,
 * и первый экран секунду стоял запасным шрифтом. Только начертания, которые есть на каждом экране
 * (среднее — только на главной), — лишнего не качаем; кириллица — отдельные файлы, в английской версии она почти не нужна.
 */
function warmFonts(home: boolean) {
  const text = isEn() ? 'A' : 'AЯ';
  const faces = ['400 1em Onest', '600 1em Onest', '700 1em Onest', '700 1em Unbounded'];
  if (home) faces.push('500 1em Onest');
  for (const f of faces) {
    void document.fonts?.load(f, text).catch(() => undefined);
  }
}

/** Отрисовка приложения — после того как main.tsx выбрал язык и загрузил словарь. */
export async function start(inTelegram: boolean) {
  // оболочка: мини-апп или сайт (на сайте от 1024 px — десктопная раскладка)
  initShell(inTelegram);
  // данные первого экрана — сразу, не после заставки: к её концу ответы уже в памяти (lib/prefetch)
  bootPrefetch(window.location.pathname, isDesktop());
  const home = window.location.pathname === '/';
  warmFonts(home);
  // вход не задерживает отрисовку: в мини-аппе — тихо по initData, на сайте — /api/auth/me по cookie
  const authReady = bootstrapAuth();
  if (home) warmHomePredict(authReady);
  // счётчик людей (раз в день, анонимно): после входа — чтобы связать устройство с аккаунтом, но не дольше 4 с
  void Promise.race([authReady, new Promise((r) => setTimeout(r, 4000))])
    .catch(() => undefined)
    .then(() => reportVisit(detectPlatform(!!telegramInitData(), isNativeApp()), authHeaders()));
  // заставка: пока собирается эмблема, не рисуем — первая отрисовка блокирует главный поток и рвёт её анимацию
  const splash = (window as { __rmSplash?: Promise<void> }).__rmSplash;
  if (splash) await Promise.race([splash, new Promise((r) => setTimeout(r, 3000))]);
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
  if (inTelegram) requestAnimationFrame(() => telegramReady());
}

