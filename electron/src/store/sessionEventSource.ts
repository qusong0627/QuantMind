import { getSessionGeneration, registerSessionReset } from './sessionBoundary';

export interface SessionBoundEventSource {
  source: EventSource;
  isCurrent(): boolean;
  close(): void;
}

/** Close private SSE streams at an account boundary and invalidate late events. */
export function createSessionBoundEventSource(
  url: string,
  onSessionInvalidated?: () => void,
): SessionBoundEventSource {
  const generation = getSessionGeneration();
  const source = new EventSource(url);
  let active = true;
  let unregisterReset = () => {};

  const close = () => {
    if (!active) return;
    active = false;
    source.close();
    unregisterReset();
  };

  unregisterReset = registerSessionReset(() => {
    if (!active) return;
    close();
    onSessionInvalidated?.();
  });

  return {
    source,
    isCurrent: () => active && generation === getSessionGeneration(),
    close,
  };
}
