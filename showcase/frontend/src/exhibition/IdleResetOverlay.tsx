import { useEffect, useRef, useState } from 'react';

interface IdleResetOverlayProps {
  /** false 이면(예: 이미 대기 화면이거나 타이머 0) 감시 중지 */
  active: boolean;
  idleTimeoutSec: number;
  countdownSec: number;
  onReset: () => void;
}

/**
 * 무인 전시장 유휴 자동 초기화 오버레이.
 * 마지막 조작 후 `idleTimeoutSec` 초가 지나면 `countdownSec` 초 카운트다운을 표시하고,
 * 조작이 없으면 앞사람의 입력·결과·마이크를 모두 정리한 뒤 대기 화면으로 복귀한다.
 */
export function IdleResetOverlay({
  active,
  idleTimeoutSec,
  countdownSec,
  onReset,
}: IdleResetOverlayProps) {
  const [remaining, setRemaining] = useState<number | null>(null);
  const lastActivityRef = useRef<number>(Date.now());
  const onResetRef = useRef(onReset);
  const cardRef = useRef<HTMLDivElement | null>(null);
  const keepBtnRef = useRef<HTMLButtonElement | null>(null);
  const prevFocusRef = useRef<HTMLElement | null>(null);
  onResetRef.current = onReset;

  useEffect(() => {
    if (!active || idleTimeoutSec <= 0) {
      setRemaining(null);
      return;
    }
    lastActivityRef.current = Date.now();
    setRemaining(null);

    const markActive = () => {
      lastActivityRef.current = Date.now();
      setRemaining((prev) => (prev !== null ? null : prev));
    };

    const events: Array<keyof WindowEventMap> = [
      'pointerdown',
      'keydown',
      'touchstart',
      'wheel',
      'input',
    ];
    for (const ev of events) {
      window.addEventListener(ev, markActive, { passive: true });
    }

    const tick = window.setInterval(() => {
      const idleSec = (Date.now() - lastActivityRef.current) / 1000;
      if (idleSec >= idleTimeoutSec) {
        const over = Math.floor(idleSec - idleTimeoutSec);
        const left = countdownSec - over;
        if (left <= 0) {
          setRemaining(null);
          onResetRef.current();
        } else {
          setRemaining(left);
        }
      }
    }, 1000);

    return () => {
      for (const ev of events) {
        window.removeEventListener(ev, markActive);
      }
      window.clearInterval(tick);
    };
  }, [active, idleTimeoutSec, countdownSec]);

  const isVisible = remaining !== null;

  // QA-09: 모달 포커스 트랩 및 닫힘 시 원래 초점 복귀
  useEffect(() => {
    if (!isVisible) return;
    prevFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    requestAnimationFrame(() => keepBtnRef.current?.focus());

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        lastActivityRef.current = Date.now();
        setRemaining(null);
        return;
      }
      if (e.key !== 'Tab' || !cardRef.current) return;
      const focusables = Array.from(
        cardRef.current.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
      if (focusables.length === 0) return;
      const first = focusables[0]!;
      const last = focusables[focusables.length - 1]!;
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      prevFocusRef.current?.focus();
    };
  }, [isVisible]);

  if (remaining === null) return null;

  const pct = Math.max(0, Math.min(100, Math.round((remaining / Math.max(1, countdownSec)) * 100)));

  return (
    <div
      className="modal-backdrop ex-idle-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="idle-reset-title"
      onClick={() => {
        lastActivityRef.current = Date.now();
        setRemaining(null);
      }}
    >
      <div
        ref={cardRef}
        className="modal-card ex-idle-card"
        onClick={(e) => e.stopPropagation()}
      >
        <span className="badge badge--accent" style={{ justifySelf: 'center' }}>
          무인 전시 자동 정리
        </span>
        <h2 id="idle-reset-title" style={{ margin: 0, fontSize: 22, textAlign: 'center' }}>
          아직 체험 중이신가요?
        </h2>
        <p className="muted" style={{ margin: 0, textAlign: 'center', fontSize: 14, lineHeight: 1.6 }}>
          다음 관람객을 위해 <strong className="mono">{remaining}초</strong> 뒤 처음 화면으로 돌아가며
          입력 내용이 초기화됩니다.
        </p>
        <div
          className="gpu-bar"
          role="progressbar"
          aria-label="초기화까지 남은 시간"
          aria-valuemin={0}
          aria-valuemax={countdownSec}
          aria-valuenow={remaining}
        >
          <div className="gpu-bar__fill" style={{ width: `${pct}%` }} />
        </div>
        <div className="row" style={{ justifyContent: 'center', gap: 10 }}>
          <button
            ref={keepBtnRef}
            type="button"
            className="btn btn--primary"
            style={{ minHeight: 48, padding: '0 24px' }}
            onClick={() => {
              lastActivityRef.current = Date.now();
              setRemaining(null);
            }}
          >
            계속 체험하기
          </button>
          <button
            type="button"
            className="btn"
            style={{ minHeight: 48, padding: '0 20px' }}
            onClick={() => {
              setRemaining(null);
              onReset();
            }}
          >
            지금 처음으로
          </button>
        </div>
      </div>
    </div>
  );
}
