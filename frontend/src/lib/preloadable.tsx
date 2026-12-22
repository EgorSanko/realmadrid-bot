import { lazy, type ComponentType } from 'react';

/**
 * lazy() с подгрузкой заранее: пока чанк не загружен — обычный lazy (Suspense), после загрузки
 * экран рисуется сразу. Простой lazy даже по готовому чанку показывает пустой fallback минимум ~300 мс.
 */
export function preloadable<P extends object>(load: () => Promise<{ default: ComponentType<P> }>) {
  let Ready: ComponentType<P> | null = null;
  const get = () =>
    load().then((m) => {
      Ready = m.default;
      return m;
    });
  const Lazy = lazy(get);
  function Screen(props: P) {
    return Ready ? <Ready {...props} /> : <Lazy {...props} />;
  }
  return Object.assign(Screen, { preload: get });
}
