import * as Dialog from '@radix-ui/react-dialog';
import { useEffect, useRef, useSyncExternalStore } from 'react';

export interface ConfirmOptions {
  title: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: 'danger' | 'primary';
}

interface PendingConfirm {
  id: number;
  options: ConfirmOptions;
  resolve: (value: boolean) => void;
}

let nextId = 1;
let current: PendingConfirm | null = null;
const queue: PendingConfirm[] = [];
const listeners = new Set<() => void>();

function notify() {
  for (const fn of listeners) fn();
}

function advance() {
  current = queue.shift() ?? null;
  notify();
}

function settle(accepted: boolean) {
  const item = current;
  if (!item) return;
  current = null;
  item.resolve(accepted);
  advance();
}

/**
 * 네이티브 `window.confirm` 을 대체하는 테마 일관 Radix 확인 모달.
 * 파괴적 작업(`tone: 'danger'`)은 항상 안전한 취소 버튼으로 초점을 이동합니다 (`A11Y-002`).
 */
export function confirmAction(options: ConfirmOptions | string): Promise<boolean> {
  const normalized: ConfirmOptions =
    typeof options === 'string'
      ? { title: '확인이 필요합니다', message: options }
      : options;
  return new Promise<boolean>((resolve) => {
    const entry: PendingConfirm = { id: nextId++, options: normalized, resolve };
    if (current === null) {
      current = entry;
      notify();
    } else {
      queue.push(entry);
    }
  });
}

function subscribe(cb: () => void) {
  listeners.add(cb);
  return () => {
    listeners.delete(cb);
  };
}

function getSnapshot(): PendingConfirm | null {
  return current;
}

export function ConfirmDialogHost() {
  const pending = useSyncExternalStore(subscribe, getSnapshot);
  const open = pending !== null;
  const opts = pending?.options;
  const isDanger = opts?.tone === 'danger';
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  const confirmRef = useRef<HTMLButtonElement | null>(null);

  // 연속 큐 다이얼로그 전환 시에도 위험 여부에 맞게 안전 버튼으로 초점을 재설정한다 (A11Y-002).
  useEffect(() => {
    if (!pending) return;
    const raf = window.requestAnimationFrame(() => {
      (isDanger ? cancelRef : confirmRef).current?.focus();
    });
    return () => window.cancelAnimationFrame(raf);
  }, [pending?.id, isDanger]);

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (!next) settle(false);
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-backdrop tf-confirm-backdrop" />
        <Dialog.Content
          className="dialog tf-confirm-dialog"
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            (isDanger ? cancelRef : confirmRef).current?.focus();
          }}
        >
          <Dialog.Title className="tf-confirm-dialog__title">
            {opts?.title ?? '확인이 필요합니다'}
          </Dialog.Title>
          <Dialog.Description className="tf-confirm-dialog__body">
            {opts?.message ?? ''}
          </Dialog.Description>
          <div className="tf-confirm-dialog__actions">
            <button
              ref={cancelRef}
              type="button"
              className="btn btn--secondary btn--sm"
              onClick={() => settle(false)}
            >
              {opts?.cancelLabel ?? '취소'}
            </button>
            <button
              ref={confirmRef}
              type="button"
              className={`btn ${isDanger ? 'btn--danger' : 'btn--primary'} btn--sm`}
              onClick={() => settle(true)}
            >
              {opts?.confirmLabel ?? '확인'}
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
