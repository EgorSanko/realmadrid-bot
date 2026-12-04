import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig, type Connect, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const DEV_IMG = path.join(ROOT, 'dev-img');
const MIME: Record<string, string> = { '.png': 'image/png', '.svg': 'image/svg+xml', '.jpg': 'image/jpeg', '.webp': 'image/webp' };

/**
 * Локальная проверка картинок. Картинки /img/* отдаёт наш сервер; здесь их нет.
 * DEV_IMG=1 — отдаём файлы из frontend/dev-img/ (в git не попадают), чего нет — 404.
 * Без DEV_IMG запросы уходят в прокси на недоступный адрес — проверка поведения при ошибке.
 */
function devImages(): Plugin {
  const handler: Connect.NextHandleFunction = (req, res, next) => {
    if (process.env.DEV_IMG !== '1' || !req.url?.startsWith('/img/')) return next();
    const rel = decodeURIComponent(req.url.split('?')[0].slice('/img/'.length));
    const file = path.resolve(DEV_IMG, rel);
    if (!file.startsWith(DEV_IMG + path.sep)) {
      res.statusCode = 400;
      return res.end();
    }
    fs.readFile(file, (err, buf) => {
      if (err) {
        res.statusCode = 404;
        return res.end();
      }
      res.setHeader('Content-Type', MIME[path.extname(file)] ?? 'application/octet-stream');
      res.setHeader('Cache-Control', 'no-store');
      res.end(buf);
    });
  };
  return {
    name: 'dev-img',
    configureServer: (s) => void s.middlewares.use(handler),
    configurePreviewServer: (s) => void s.middlewares.use(handler),
  };
}

/**
 * Приложение стартует цепочкой: index.html → маленький входной чанк (язык, Telegram) → import('./boot')
 * (React, роутер, главный экран, ~100 kB gzip) и его CSS. О boot браузер узнаёт, только выполнив входной чанк, —
 * лишний круг по сети на холодном старте. Подсказываем сразу в index.html: modulepreload чанка boot
 * со всеми его статическими зависимостями и preload его стилей — качаются параллельно с входным чанком.
 */
function preloadBoot(): Plugin {
  return {
    name: 'preload-boot',
    apply: 'build',
    transformIndexHtml: {
      order: 'post',
      handler(html, ctx) {
        const chunks = Object.values(ctx.bundle ?? {}).flatMap((c) => (c.type === 'chunk' ? [c] : []));
        const boot = chunks.find((c) => c.facadeModuleId?.split(path.sep).join('/').endsWith('/src/boot.tsx'));
        if (!boot) return html;
        const js = new Set<string>();
        const css = new Set<string>();
        const walk = (name: string) => {
          const c = chunks.find((x) => x.fileName === name);
          if (!c || js.has(name)) return;
          js.add(name);
          (c as { viteMetadata?: { importedCss?: Set<string> } }).viteMetadata?.importedCss?.forEach((f) => css.add(f));
          c.imports.forEach(walk);
        };
        walk(boot.fileName);
        // что уже подключено самим Vite (входной чанк и его зависимости) — не дублируем
        const fresh = (f: string) => !html.includes(`/${f}"`);
        return [
          ...[...js].filter(fresh).map((f) => ({ tag: 'link', attrs: { rel: 'modulepreload', crossorigin: true, href: `/${f}` }, injectTo: 'head' as const })),
          ...[...css].filter(fresh).map((f) => ({ tag: 'link', attrs: { rel: 'preload', as: 'style', crossorigin: true, href: `/${f}` }, injectTo: 'head' as const })),
        ];
      },
    },
  };
}

// 127.0.0.1:1 — заведомо недоступно: картинки честно не грузятся
const proxy = {
  '/api': 'http://127.0.0.1:8000',
  '/img': 'http://127.0.0.1:1',
};

// Домен нигде не зашит: клиент ходит только по относительным путям /api и /img.
export default defineConfig({
  plugins: [react(), devImages(), preloadBoot()],
  build: {
    target: 'es2020',
    assetsInlineLimit: 0, // шрифты — отдельными файлами в /assets, не base64
    // hls.js (~575 kB, ~180 kB gzip) — отдельный ленивый чанк, грузится только при включённом эфире
    chunkSizeWarningLimit: 600,
  },
  server: { proxy },
  preview: { proxy },
});
