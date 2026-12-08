import { useState } from 'react';
import type { GpuStatus, RunSummary } from '../api.ts';
import { fmtLatencyTransparent, labelEngine, labelModule } from '../labels.ts';

interface LocalGpuStoryProps {
  gpu: GpuStatus | null;
  runs: RunSummary[];
  teamflowAppUrl?: string;
  onSelectRun: (runId: string) => void;
  onOpenExpert: () => void;
  onFinishAndReset: () => void;
}

const BRAIN_ROLES = [
  {
    id: 'asr',
    role: '① 듣기 · 고속 음성 인식 (STT)',
    metaphor:
      '한국어·영어 회의 음성을 실시간 자막 및 회의록으로 받아씁니다. VAD 무음 필터와 추임새 반복 축약으로 긴 회의도 안정적으로 처리합니다.',
    modelHint: 'faster-whisper large-v3-turbo (선택: Qwen3-ASR-1.7B) · 32~49분 회의 16~48배속 실측',
    matchKeys: ['whisper', 'asr', 'qwen3-asr'],
  },
  {
    id: 'diar',
    role: '② 발언자 구분 (Diarization)',
    metaphor:
      '온라인 회의는 각자 트랙으로 100% 화자를 확정하고, 단일 마이크 대면 녹음만 목소리 특징으로 발언자를 자동 분리합니다(개인 성문 미저장).',
    modelHint: '멀티트랙 GCC-PHAT + 대면 pyannote/speaker-diarization-3.1',
    matchKeys: ['pyannote', 'diar'],
  },
  {
    id: 'llm',
    role: '③ 회의 이해 · 업무 추출 (LLM)',
    metaphor:
      '요약·결정·업무 후보(담당자·마감일·근거 #ID)를 JSON으로 추출합니다. 30~60분 회의는 Map-Reduce 분할, 근거 없는 환각·예시 복사는 검증기가 차단합니다.',
    modelHint: 'Qwen/Qwen2.5-3B-Instruct (Map-Reduce + 환각 검증기 · 번역 비교: NLLB-200)',
    matchKeys: ['qwen2.5', 'llm', 'translate', 'nllb'],
  },
  {
    id: 'embed',
    role: '④ 의미 검색 · 중복 경고 · 비효율 (Embedding)',
    metaphor:
      '단어 표기가 달라도 의미 벡터로 기존 칸반 중복 업무(예: 판넬↔패널)를 20ms 내에 경고하고, 근거 기반 Q&A와 반복·주제이탈을 탐지합니다.',
    modelHint: 'BAAI/bge-m3 다국어 밀집 임베딩 · 본체/체험관 단일 허브(:8830) VRAM 공유',
    matchKeys: ['bge', 'embed'],
  },
] as const;

export function LocalGpuStory({
  gpu,
  runs,
  teamflowAppUrl,
  onSelectRun,
  onOpenExpert,
  onFinishAndReset,
}: LocalGpuStoryProps) {
  const [showAllRuns, setShowAllRuns] = useState(false);
  const loaded = gpu?.loaded_models ?? [];
  const loadedBlob = loaded.map((m) => `${m.slot} ${m.model_name}`.toLowerCase()).join(' ');
  const vramPct =
    gpu && gpu.gpu.vram_total_mb > 0
      ? Math.max(0, Math.min(100, Math.round((gpu.gpu.vram_used_mb / gpu.gpu.vram_total_mb) * 100)))
      : 0;
  const vramUsedGb = gpu ? (gpu.gpu.vram_used_mb / 1024).toFixed(1) : '-';
  const vramTotalGb = gpu ? (gpu.gpu.vram_total_mb / 1024).toFixed(0) : '-';
  const deviceShort =
    gpu === null
      ? '확인 중…'
      : gpu.gpu.available
        ? (gpu.gpu.device_name || '내 PC 그래픽카드').replace(/^NVIDIA\s+GeForce\s+/i, '')
        : 'CPU 모드';

  return (
    <div className="ex-tour">
      <div className="ex-tour__head">
        <div>
          <span className="badge badge--accent">코스 04 · 100% 이 PC 안에서 실행</span>
          <h1 className="ex-tour__title">진짜 이 PC 그래픽카드로 돌아갈까?</h1>
          <p className="ex-tour__sub">
            외부 유료 서버에 회의 음성을 보내지 않습니다.{' '}
            <strong>지금 눈앞 컴퓨터의 그래픽카드 안에서 AI가 직접 계산하는 실시간 상태</strong>를
            확인해 보세요.
          </p>
        </div>
      </div>

      {/* 4대 핵심 지표 카드 */}
      <div className="ex-kpi-grid">
        <div className="ex-kpi-card">
          <span className="ex-kpi-card__label">외부 유료 서버 비용</span>
          <strong className="ex-kpi-card__val ex-kpi-card__val--ok">0원</strong>
          <span className="muted" style={{ fontSize: 12 }}>
            외부 유료 결제·월 과금 없이 무료 무제한
          </span>
        </div>
        <div className="ex-kpi-card">
          <span className="ex-kpi-card__label">외부 서버 음성 전송</span>
          <strong className="ex-kpi-card__val ex-kpi-card__val--ok">0건</strong>
          <span className="muted" style={{ fontSize: 12 }}>
            회의록·목소리가 PC 밖으로 나가지 않음
          </span>
        </div>
        <div className="ex-kpi-card">
          <span className="ex-kpi-card__label">작동 중인 그래픽카드</span>
          <strong className="ex-kpi-card__val">{deviceShort}</strong>
          <span className="muted" style={{ fontSize: 12 }}>
            {gpu?.gpu.temperature_c != null
              ? `현재 온도 ${gpu.gpu.temperature_c}°C · 사용률 ${gpu.gpu.utilization_pct ?? 0}%`
              : '실시간 장치 상태 연결됨'}
          </span>
        </div>
        <div className="ex-kpi-card">
          <span className="ex-kpi-card__label">그래픽카드 메모리 사용량</span>
          <strong className="ex-kpi-card__val mono">
            {gpu ? `${vramUsedGb} / ${vramTotalGb} GB` : '확인 중…'}
          </strong>
          <div
            className="gpu-bar"
            role="progressbar"
            aria-label="그래픽카드 메모리 사용률"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={vramPct}
          >
            <div className="gpu-bar__fill" style={{ width: `${vramPct}%` }} />
          </div>
        </div>
      </div>

      {/* 4대 AI 두뇌 역할 카드 */}
      <div className="card">
        <div className="row" style={{ justifyContent: 'space-between' }}>
          <div>
            <strong>이 PC 그래픽카드에서 함께 일하는 4가지 AI 역할</strong>
            <p className="muted" style={{ margin: '4px 0 0', fontSize: 13 }}>
              현재 {loaded.length}개 AI 모델이 그래픽카드 메모리에 상주해 4가지 역할을 나누어 맡고
              있으며, 초록색 역할은 1~3초 안에 즉시 응답합니다.
            </p>
          </div>
          <span className="badge badge--ok">상주 모델 {loaded.length}개 대기 중</span>
        </div>

        <div className="grid-2">
          {BRAIN_ROLES.map((brain) => {
            const isHot = brain.matchKeys.some((k) => loadedBlob.includes(k));
            return (
              <div key={brain.id} className="ex-brain-card">
                <div className="row" style={{ justifyContent: 'space-between' }}>
                  <strong>{brain.role}</strong>
                  <span className={`badge ${isHot ? 'badge--ok' : ''}`}>
                    {isHot ? '즉시 대기 중 (1~3초 응답)' : '요청 시 자동 기동'}
                  </span>
                </div>
                <p style={{ margin: 0, fontSize: 13, lineHeight: 1.5 }}>{brain.metaphor}</p>
                <span className="mono muted" style={{ fontSize: 11 }}>
                  사용 엔진: {brain.modelHint}
                </span>
              </div>
            );
          })}
        </div>
      </div>

      {/* 방금 내가 실행한 속도 기록 (P2-02 & P2-07: 캐시/실시간 구분 + 잘림 없는 더보기) */}
      <div className="card">
        <div className="row" style={{ justifyContent: 'space-between' }}>
          <div>
            <strong>방금 체험한 실제 처리 속도 ({runs.length}건)</strong>
            <p className="muted" style={{ margin: '4px 0 0', fontSize: 12 }}>
              가짜 미리보기가 아니라 방금 이 PC에서 직접 계산된 결과입니다. 항목을 누르면 상세 결과를 확인할 수 있습니다.
            </p>
          </div>
          {runs.length > 5 && (
            <button
              type="button"
              className="btn btn--sm"
              onClick={() => setShowAllRuns((prev) => !prev)}
            >
              {showAllRuns ? '최근 5건만 보기' : `전체 ${runs.length}건 모두 보기`}
            </button>
          )}
        </div>

        {runs.length === 0 ? (
          <p className="muted" style={{ margin: 0, fontSize: 13 }}>
            아직 실행 기록이 없습니다. 01~03번 코스에서 버튼 하나만 눌러 보시면 여기에 실제 처리 속도가 쌓입니다.
          </p>
        ) : (
          <div className="seg-list" style={{ maxHeight: 'none', overflow: 'visible' }}>
            {(showAllRuns ? runs : runs.slice(0, 5)).map((r) => {
              const latencyKind =
                r.module_type === 'pre_meeting_brief'
                  ? 'rule'
                  : r.module_type === 'semantic_qa' ||
                      r.module_type === 'inefficiency' ||
                      r.module_type === 'chat_to_task'
                    ? 'search'
                    : 'gpu';
              return (
                <button
                  key={r.id}
                  type="button"
                  className="seg-row seg-row--btn"
                  onClick={() => onSelectRun(r.id)}
                >
                  <div className="seg-row__head">
                    <div className="row">
                      <span className="badge badge--accent">{labelModule(r.module_type)}</span>
                      {r.preview && <span className="ex-run-preview">{r.preview}</span>}
                    </div>
                    <span className="badge badge--ok mono">
                      {fmtLatencyTransparent(r.latency_ms, {
                        cached: Boolean(r.cached),
                        kind: latencyKind,
                      })}
                      {r.rtf != null && r.rtf > 0
                        ? ` · 실시간 대비 ${(1 / Math.max(0.01, r.rtf)).toFixed(1)}배 빠름`
                        : ''}
                    </span>
                  </div>
                  <span className="mono muted" style={{ fontSize: 11 }}>
                    사용 AI: {labelEngine(r.model_name)}
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* QA-11 / P10: 일반 관람객 체험 완료 마무리 카드 + 초기화 CTA */}
      <div className="ex-finish-card">
        <div>
          <span className="badge badge--ok">4가지 체험 완료</span>
          <h2 style={{ margin: '8px 0 4px', fontSize: 20 }}>
            회의 정리부터 다국어 자막 · 근거 답변까지, 이 PC 안에서 끝납니다.
          </h2>
          <p className="muted" style={{ margin: 0, fontSize: 14 }}>
            체험을 마치셨다면 아래 버튼으로 기록을 비우고 다음 관람객을 위해 처음 화면으로 돌려 두실 수 있습니다.
          </p>
        </div>
        <div className="row">
          <button
            type="button"
            className="btn btn--primary"
            style={{ minHeight: 50, padding: '0 22px' }}
            onClick={onFinishAndReset}
          >
            체험 마치기 · 처음 화면으로 (기록 초기화)
          </button>
          <button
            type="button"
            className="btn"
            style={{ minHeight: 50 }}
            onClick={onOpenExpert}
          >
            전문가 · 심사위원 실험실 열기 →
          </button>
          {teamflowAppUrl && (
            <a
              className="btn"
              style={{ minHeight: 50 }}
              href={teamflowAppUrl}
              target="_blank"
              rel="noreferrer"
              title="실사용 팀 협업 웹앱으로 이동합니다 (팀 계정 로그인 필요)"
            >
              실제 TeamFlow 서비스 (로그인 필요) ↗
            </a>
          )}
        </div>
      </div>
    </div>
  );
}
