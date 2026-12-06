import type { StreamState } from '../lib/stream';
import { isNativeApp } from '../lib/shell';
import { t } from '../lib/i18n';
import { Player } from './Player';

/**
 * Блок трансляции на главной: только пока эфир включён. Заглушку «трансляция появится здесь» убрали —
 * люди думали, что транслироваться будут все матчи. В приложении из RuStore блока нет (hls.js не грузится).
 */
export function StreamBlock({ stream }: { stream: StreamState | null }) {
  if (isNativeApp()) return null;
  if (stream?.live && stream.url) {
    return (
      <section className="stream" aria-label={t('Трансляция')}>
        <Player key={stream.url} src={stream.url} title={stream.title} />
        {stream.title && <p className="stream__title">{stream.title}</p>}
      </section>
    );
  }
  return null;
}
