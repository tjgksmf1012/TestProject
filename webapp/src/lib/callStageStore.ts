import { confirmAction } from '../components/ConfirmDialog.tsx';

export type CallLaunch = {
  projectId: number;
  minimized: boolean;
  opener: HTMLElement | null;
  initialMode?: 'multitrack' | 'single';
} | null;

let launch: CallLaunch = null;
let switchInProgress = false;
let recordingActiveChecker: (() => boolean) | null = null;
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

/** 현재 녹음/통화 진행 여부를 CallStageModal 에서 등록해 프로젝트 전환 시 위험 경고를 표시합니다 (`FE-016`). */
export function registerCallRecordingChecker(checker: (() => boolean) | null): void {
  recordingActiveChecker = checker;
}

/** 현재 프로젝트를 명시해야 회의 창을 열 수 있습니다. */
export function triggerInstantCall(
  projectId: number | undefined,
  initialMode?: 'multitrack' | 'single',
): void {
  if (projectId !== undefined && Number.isSafeInteger(projectId) && projectId > 0) {
    if (launch && launch.projectId !== projectId) {
      if (switchInProgress) return;
      switchInProgress = true;
      const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const recordingActive = recordingActiveChecker?.() ?? false;
      void confirmAction({
        title: recordingActive ? '녹음 중인 회의 종료 및 전환' : '다른 프로젝트 회의 전환',
        message: recordingActive
          ? '현재 회의 녹음이 진행 중입니다. 다른 프로젝트 회의로 전환하면 지금 녹음이 중단될 수 있습니다. 계속할까요?'
          : '다른 프로젝트의 회의 창이 열려 있습니다. 현재 회의 창을 닫고 이 프로젝트 회의로 전환할까요?',
        confirmLabel: recordingActive ? '녹음 중단 후 전환' : '전환',
        tone: recordingActive ? 'danger' : 'primary',
      })
        .then((ok) => {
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
        })
        .finally(() => {
          switchInProgress = false;
        });
      return;
    }
    publishCallLaunch(
      launch
        ? {
            ...launch,
            minimized: false,
            ...(initialMode ? { initialMode } : {}),
          }
        : {
            projectId,
            minimized: false,
            opener: document.activeElement instanceof HTMLElement ? document.activeElement : null,
            initialMode,
          },
    );
  }
}
