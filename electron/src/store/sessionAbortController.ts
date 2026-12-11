import { getSessionGeneration, registerSessionReset } from './sessionBoundary';

/** Keep fetch requests and their streaming callbacks inside one login session. */
export function createSessionBoundAbortController() {
  const generation = getSessionGeneration();
  const controller = new AbortController();
  let active = true;
  const dispose = () => {
    active = false;
    unregisterReset();
  };
  const abort = () => {
    dispose();
    controller.abort();
  };
  const unregisterReset = registerSessionReset(abort);

  return {
    signal: controller.signal,
    isCurrent: () => active && !controller.signal.aborted && generation === getSessionGeneration(),
    abort,
    dispose,
  };
}
