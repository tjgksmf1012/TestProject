import { confirmAction } from '../components/ConfirmDialog.tsx';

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
    if (launch && launch.projectId !== projectId) {
      const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      void confirmAction({
        title: '다른 프로젝트 회의 전환',
        message: '다른 프로젝트의 회의 창이 열려 있습니다. 현재 회의 창을 닫고 이 프로젝트 회의로 전환할까요?',
        confirmLabel: '전환',
        tone: 'primary',
      }).then((ok) => {
        if (!ok) {
          if (launch) publishCallLaunch({ ...launch, minimized: false });
          return;
        }
        publishCallLaunch({
          projectId,
          minimized: false,
          opener,
          initialMode,
        });
      });
      return;
    }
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
