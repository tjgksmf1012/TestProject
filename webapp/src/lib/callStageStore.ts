export type CallLaunch = {
  projectId: number;
  minimized: boolean;
  opener: HTMLElement | null;
  initialMode?: 'multitrack' | 'single';
} | null;

let launch: CallLaunch = null;
const listeners = new Set<() => void>();

export function getCallLaunch(): CallLaunch {
  return launch;
}

export function publishCallLaunch(next: CallLaunch): void {
  launch = next;
  listeners.forEach((notify) => notify());
}

export function subscribeCallLaunch(notify: () => void): () => void {
  listeners.add(notify);
  return () => {
    listeners.delete(notify);
  };
}

/** 현재 프로젝트를 명시해야 회의 창을 열 수 있습니다. */
export function triggerInstantCall(
  projectId: number | undefined,
  initialMode?: 'multitrack' | 'single',
): void {
  if (projectId !== undefined && Number.isSafeInteger(projectId) && projectId > 0) {
    publishCallLaunch(
      launch
        ? { ...launch, minimized: false, ...(initialMode ? { initialMode } : {}) }
        : {
            projectId,
            minimized: false,
            opener: document.activeElement instanceof HTMLElement ? document.activeElement : null,
            initialMode,
          },
    );
  }
}
