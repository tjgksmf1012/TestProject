import { useEffect, useState } from 'react';

interface InferenceLoadingCardProps {
  label: string;
  hint?: string;
  onCancel?: () => void;
}

/**
 * 로컬 GPU 추론 진행 중 스켈레톤 + 경과 시간 + 취소 카드 (UX-002).
 * 첫 실행 시 모델 VRAM 적재로 5~15초 걸리는 체감 지연을 투명하게 안내합니다.
 */
export function InferenceLoadingCard({ label, hint, onCancel }: InferenceLoadingCardProps) {
  const [elapsedMs, setElapsedMs] = useState(0);

  useEffect(() => {
    const started = performance.now();
    const timer = window.setInterval(() => {
      setElapsedMs(performance.now() - started);
    }, 100);
    return () => window.clearInterval(timer);
  }, []);

  const sec = (elapsedMs / 1000).toFixed(1);

  return (
    <div className="card loading-card" role="status" aria-live="polite">
      <div className="row" style={{ justifyContent: 'space-between' }}>
        <div className="row">
          <span className="loading-dot" aria-hidden="true" />
          <strong>{label}</strong>
          <span className="badge mono">경과 {sec}초</span>
        </div>
        {onCancel && (
          <button type="button" className="btn btn--sm" onClick={onCancel}>
            요청 취소
          </button>
        )}
      </div>
      <p className="muted" style={{ margin: 0, fontSize: 12 }}>
        {hint ?? '첫 실행 시 로컬 GPU 메모리에 AI 모델을 불러오느라 5~15초 정도 걸릴 수 있습니다.'}
      </p>
      <div className="skel-lines" aria-hidden="true">
        <div className="skel-line" style={{ width: '88%' }} />
        <div className="skel-line" style={{ width: '64%' }} />
        <div className="skel-line" style={{ width: '76%' }} />
      </div>
    </div>
  );
}
