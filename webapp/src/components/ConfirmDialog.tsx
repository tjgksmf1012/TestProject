import * as Dialog from '@radix-ui/react-dialog';
import { useSyncExternalStore } from 'react';

export interface ConfirmOptions {
  title: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: 'danger' | 'primary';
}

interface PendingConfirm {
  options: ConfirmOptions;
  resolve: (value: boolean) => void;
}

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
 * 화면·컴포넌트·스토어 어디서든 `await confirmAction(...)` 으로 호출합니다.
 */
export function confirmAction(options: ConfirmOptions | string): Promise<boolean> {
  const normalized: ConfirmOptions =
    typeof options === 'string'
      ? { title: '확인이 필요합니다', message: options }
      : options;
  return new Promise<boolean>((resolve) => {
    const entry: PendingConfirm = { options: normalized, resolve };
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
          aria-label={opts?.title ?? '확인'}
        >
          <Dialog.Title className="tf-confirm-dialog__title">
            {opts?.title ?? '확인이 필요합니다'}
          </Dialog.Title>
          <Dialog.Description className="tf-confirm-dialog__body">
            {opts?.message ?? ''}
          </Dialog.Description>
          <div className="tf-confirm-dialog__actions">
            <button
              type="button"
              className="btn btn--secondary btn--sm"
              onClick={() => settle(false)}
            >
              {opts?.cancelLabel ?? '취소'}
            </button>
            <button
              type="button"
              className={`btn ${isDanger ? 'btn--danger' : 'btn--primary'} btn--sm`}
              autoFocus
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
