import { useEffect, useState } from 'react';
import type { GpuStatus } from '../api.ts';

interface AttractScreenProps {
  gpu: GpuStatus | null;
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  onStartExhibition: () => void;
  onQuickStartMeeting: () => void;
  onOpenExpert: () => void;
}

const STORY_STEPS = [
  {
    step: '01',
    badge: '회의 말하기',
    headline: '팀원들이 평소처럼 이야기합니다',
    speaker: '이하늘',
    quote: '“제가 이번 주 금요일까지 발표 자료와 홍보 포스터 초안을 맡아서 정리하겠습니다.”',
    sub: '외부 녹음 서버 없이 이 PC 안에서 실시간으로 음성을 듣습니다',
  },
  {
    step: '02',
    badge: '실시간 자막 · 번역',
    headline: '1초 만에 자막과 외국어 번역이 뜹니다',
    speaker: '실시간 영어 번역',
    quote: '“I will organize the presentation slides and promotional poster draft by this Friday.”',
    sub: '참여자마다 원하는 언어(영어·일본어·중국어·스페인어)로 동시에 볼 수 있습니다',
  },
  {
    step: '03',
    badge: '할 일 & 근거 자동 정리',
    headline: '말한 내용이 곧바로 할 일 카드가 됩니다',
    speaker: '자동 생성된 할 일 카드',
    quote: '발표 자료 및 홍보 포스터 초안 정리',
    meta: ['담당: 이하늘', '마감: 금요일', '원래 발언 #2 연결'],
    sub: 'AI가 지어내지 않고 실제 발언 근거와 함께 팀 확인을 거쳐 등록됩니다',
  },
] as const;

export function AttractScreen({
  gpu,
  theme,
  onToggleTheme,
  onStartExhibition,
  onQuickStartMeeting,
  onOpenExpert,
}: AttractScreenProps) {
  const [stepIdx, setStepIdx] = useState(0);

  useEffect(() => {
    const reduceMotion =
      typeof window !== 'undefined' &&
      window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    if (reduceMotion) return;
    const id = window.setInterval(() => {
      setStepIdx((prev) => (prev + 1) % STORY_STEPS.length);
    }, 3800);
    return () => window.clearInterval(id);
  }, []);

  const current = STORY_STEPS[stepIdx] ?? STORY_STEPS[0];
  const gpuShort = gpu?.gpu.available
    ? (gpu.gpu.device_name || 'PC 그래픽카드').replace(/^NVIDIA GeForce\s+/i, '')
    : '이 PC';
  const prewarm = gpu?.prewarm;
  const warmingLabel =
    prewarm?.state === 'warming'
      ? `AI 엔진 준비 중 (${prewarm.ready.length}/${prewarm.total})`
      : `${gpuShort} 직접 실행 중 · 외부 서버 요금 0원`;

  return (
    <div className="ex-attract">
      <header className="ex-attract__top">
        <div className="brand">
          <span className="brand__dot" aria-hidden="true" />
          <div>
            <div className="brand__title brand__title--lg">TeamFlow AI 체험관</div>
            <div className="brand__sub">설명 없이 직접 눌러보는 우리 PC 안의 AI 회의 비서</div>
          </div>
        </div>
        <div className="row">
          <span className="ex-trust-pill">
            <span className="ex-live-dot" aria-hidden="true" />
            {warmingLabel}
          </span>
          <button
            type="button"
            className="btn btn--sm"
            onClick={onOpenExpert}
            title="심사위원·개발자용 9개 상세 AI 실험실로 전환"
          >
            전문가 실험실
          </button>
          <button
            type="button"
            className="btn btn--sm theme-btn-label"
            onClick={onToggleTheme}
            aria-label={theme === 'dark' ? '밝은 화면으로 전환' : '어두운 화면으로 전환'}
          >
            <span aria-hidden="true">{theme === 'dark' ? '☀' : '☾'}</span>
            <span>{theme === 'dark' ? '밝게' : '어둡게'}</span>
          </button>
        </div>
      </header>

      <main id="main-content" className="ex-attract__main" tabIndex={-1}>
        <section className="ex-attract__hero" aria-label="TeamFlow AI 소개">
          <p className="ex-eyebrow">회의 녹음 · 실시간 자막 · 외국어 번역 · 할 일 자동 정리</p>
          <h1 className="ex-attract__title">
            회의만 하세요.
            <br />
            <span className="ex-attract__accent">정리와 할 일 추출은</span>
            <br />
            AI가 끝냅니다.
          </h1>
          <p className="ex-attract__lead">
            외부 유료 서버로 목소리를 보내지 않고, 지금 눈앞의 PC 그래픽카드 안에서 직접 작동합니다.
            <br />
            설명 없이 버튼 한 번만 눌러 1분 만에 직접 체험해 보세요.
          </p>

          <div className="ex-attract__cta-wrap">
            <button
              type="button"
              className="btn btn--primary ex-cta-giant"
              onClick={onQuickStartMeeting}
            >
              <span>▶ 1클릭 체험: 회의 녹음 10초 정리 바로 해보기</span>
            </button>
            <button
              type="button"
              className="btn ex-cta-sub"
              onClick={onStartExhibition}
            >
              4가지 체험 코스 전체 보기 →
            </button>
          </div>

          <div className="ex-trust-strip" aria-label="핵심 특징">
            <div className="ex-trust-item">
              <strong>외부 서버 요금 0원</strong>
              <span>이 PC 안에서 직접 계산</span>
            </div>
            <div className="ex-trust-item">
              <strong>회의 원문 근거 연결</strong>
              <span>없는 내용은 모른다고 답변</span>
            </div>
            <div className="ex-trust-item">
              <strong>설명 없이 1분 체험</strong>
              <span>타이핑 없이 클릭만으로</span>
            </div>
          </div>
        </section>

        <section className="ex-attract__preview" aria-label="작동 흐름 미리보기">
          <div className="ex-story-card">
            <div className="ex-story-card__head">
              <span className="badge badge--accent">흐름 {current.step}</span>
              <span className="ex-story-card__tag">{current.badge}</span>
            </div>

            <h2 className="ex-story-card__title">{current.headline}</h2>

            <div className="ex-story-bubble">
              <div className="ex-story-bubble__who">{current.speaker}</div>
              <p className="ex-story-bubble__text">{current.quote}</p>
              {'meta' in current && current.meta && (
                <div className="row" style={{ marginTop: 10 }}>
                  {current.meta.map((m) => (
                    <span key={m} className="badge badge--ok">
                      {m}
                    </span>
                  ))}
                </div>
              )}
            </div>

            <p className="ex-story-card__sub">{current.sub}</p>

            <div className="ex-story-dots" role="tablist" aria-label="미리보기 단계">
              {STORY_STEPS.map((st, idx) => (
                <button
                  key={st.step}
                  type="button"
                  role="tab"
                  aria-selected={idx === stepIdx}
                  className={`ex-story-dot${idx === stepIdx ? ' is-active' : ''}`}
                  onClick={() => setStepIdx(idx)}
                >
                  <span>{st.step}</span>
                  <span>{st.badge}</span>
                </button>
              ))}
            </div>
          </div>
        </section>
      </main>
    </div>
  );
}
