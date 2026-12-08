import { useCallback, useEffect, useRef, useState } from 'react';
import {
  isAbortError,
  showcaseApi,
  type SampleAudioItem,
  type SynthMeetingResult,
} from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import { fmtLatency, labelEngine } from '../labels.ts';
import type { ScriptUtterance } from '../labs/MeetingLabs.tsx';

interface MeetingStoryTourProps {
  sampleAudioFiles: string[];
  sampleAudioCatalog?: SampleAudioItem[];
  sprintUtterances: ScriptUtterance[];
  ineffUtterances: ScriptUtterance[];
  autoRunNonce?: number;
  onRunComplete?: () => void;
  onNextCourse: () => void;
}

type ScenarioId = 'audio-full' | 'ineff-check' | 'custom' | 'custom-audio';

interface RunOptions {
  customLines?: ScriptUtterance[];
  sampleFile?: string;
  sampleLang?: string;
  audioTitle?: string;
  downloadUrl?: string;
  audioFilename?: string;
}

interface UnifiedResult {
  scenario: ScenarioId;
  engine: string;
  audioUrl?: string;
  downloadUrl?: string;
  audioFilename?: string;
  audioTitle?: string;
  speakerCount?: number;
  diarizationNote?: string | null;
  sttLatencyMs?: number;
  utterances: Array<ScriptUtterance & { labelKo?: string; confidence?: number }>;
  summary: string;
  decisions: string[];
  unresolved: string[];
  nextAgenda: string[];
  tasks: Array<{
    title: string;
    assignee_hint: string | null;
    due_date_hint: string | null;
    evidence_ids: number[];
  }>;
  signals: Array<{
    kind: string;
    kind_ko: string;
    score: number;
    method: string;
    detail: string;
    utterance_ids?: number[];
  }>;
  totalLatencyMs: number;
}

function cleanHint(v: string | null | undefined): string | null {
  if (!v) return null;
  const s = v.trim();
  if (!s || /^(null|none|n\/a|미정|없음)$/i.test(s)) return null;
  return s;
}

function parseDialogueText(raw: string): ScriptUtterance[] {
  return raw
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
    .map((line, i) => {
      const m = line.match(/^([가-힣a-zA-Z0-9_\s]{1,18})\s*[:：]\s*(.+)$/);
      return {
        id: i + 1,
        speaker: m ? m[1]!.trim() : `참여자 ${i + 1}`,
        text: m ? m[2]!.trim() : line,
        start_sec: i * 5,
        end_sec: i * 5 + 4.5,
      };
    });
}

export function MeetingStoryTour({
  sampleAudioFiles,
  sampleAudioCatalog = [],
  sprintUtterances,
  ineffUtterances,
  autoRunNonce = 0,
  onRunComplete,
  onNextCourse,
}: MeetingStoryTourProps) {
  const [scenario, setScenario] = useState<ScenarioId>('audio-full');
  const [activeSample, setActiveSample] = useState<string>(sampleAudioFiles[0] ?? '');
  const [busy, setBusy] = useState(false);
  const [synthBusy, setSynthBusy] = useState(false);
  const [synthPreview, setSynthPreview] = useState<SynthMeetingResult | null>(null);
  const [stepLabel, setStepLabel] = useState('');
  const [stepIndex, setStepIndex] = useState(0); // 1, 2, 3
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<UnifiedResult | null>(null);
  const [highlightedId, setHighlightedId] = useState<number | null>(null);
  const [customOpen, setCustomOpen] = useState(false);
  const [customText, setCustomText] = useState(
    '김민수: 이번 주 발표 자료는 수요일까지 초안을 확정하기로 결정했습니다.\n이하늘: 네, 제가 수요일 오후까지 홍보 포스터와 발표 영상을 맡아서 정리하겠습니다.\n박서연: 아 그런데 어제 먹은 점심 파스타 집이 진짜 맛있더라고요.',
  );

  const abortRef = useRef<AbortController | null>(null);
  const uttRefs = useRef<Map<number, HTMLDivElement>>(new Map());
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const busyRef = useRef(false);
  const lastAutoRunRef = useRef(0);
  const onRunCompleteRef = useRef(onRunComplete);
  onRunCompleteRef.current = onRunComplete;

  useEffect(() => () => abortRef.current?.abort(), []);

  useEffect(() => {
    if (!activeSample && sampleAudioFiles[0]) {
      setActiveSample(sampleAudioFiles[0]);
    }
  }, [activeSample, sampleAudioFiles]);

  const jumpToEvidence = (uid: number) => {
    setHighlightedId(uid);
    const el = uttRefs.current.get(uid);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  };

  const playFromSec = (sec: number) => {
    if (!audioRef.current) return;
    audioRef.current.currentTime = Math.max(0, sec);
    void audioRef.current.play().catch(() => undefined);
  };

  const runPipeline = useCallback(
    async (targetScenario: ScenarioId, opts?: RunOptions) => {
      if (busyRef.current) return;
      busyRef.current = true;
      setScenario(targetScenario);
      setBusy(true);
      setError(null);
      setResult(null);
      setHighlightedId(null);

      const ctrl = new AbortController();
      abortRef.current = ctrl;
      const t0 = performance.now();

      try {
        let baseUtterances: ScriptUtterance[] = [];
        let audioUrl: string | undefined;
        let downloadUrl: string | undefined;
        let audioFilename: string | undefined;
        let audioTitle: string | undefined;
        let speakerCount: number | undefined;
        let diarizationNote: string | null | undefined;
        let sttLatencyMs: number | undefined;

        if (targetScenario === 'custom-audio' && opts?.customLines && opts.customLines.length > 0) {
          setStepIndex(1);
          setStepLabel('1/3 단계 · 입력하신 대사로 다중 화자 회의 녹음(WAV)을 합성하고 받아쓰는 중…');
          const synth = await showcaseApi.synthMeeting(
            {
              utterances: opts.customLines.map((u) => ({ speaker: u.speaker, text: u.text })),
              filename_hint: 'teamflow_custom_meeting.wav',
            },
            ctrl.signal,
          );
          setSynthPreview(synth);
          audioUrl = synth.audio_url;
          downloadUrl = synth.download_url;
          audioFilename = synth.filename;
          audioTitle = `직접 합성한 회의 녹음 (${synth.speaker_count}인 · ${synth.duration_sec}초)`;

          const hasKorean = opts.customLines.some((u) => /[가-힣]/.test(u.text));
          const form = new FormData();
          form.append('synth_audio_id', synth.audio_id);
          form.append('engine', 'faster-whisper');
          form.append('language', hasKorean ? 'ko' : 'auto');
          form.append('diarize', 'true');
          const sttRes = await showcaseApi.sttFile(form, ctrl.signal);
          sttLatencyMs = sttRes.latency_ms;
          diarizationNote = sttRes.diarization_note ?? null;
          speakerCount = sttRes.speakers.length;
          baseUtterances = sttRes.segments.map((seg, i) => ({
            id: i + 1,
            speaker: seg.speaker,
            start_sec: seg.start_sec,
            end_sec: seg.end_sec,
            text: seg.text,
          }));
          if (baseUtterances.length === 0) {
            baseUtterances = opts.customLines;
          }
        } else if (opts?.customLines && opts.customLines.length > 0) {
          baseUtterances = opts.customLines;
        } else if (targetScenario === 'audio-full' && sampleAudioFiles.length > 0) {
          const sampleFile = opts?.sampleFile || sampleAudioFiles[0]!;
          setActiveSample(sampleFile);
          const catalogItem = sampleAudioCatalog.find((c) => c.filename === sampleFile);
          audioUrl = catalogItem?.audio_url ?? showcaseApi.sampleAudioUrl(sampleFile);
          downloadUrl =
            opts?.downloadUrl ??
            catalogItem?.download_url ??
            showcaseApi.sampleAudioDownloadUrl(sampleFile);
          audioFilename = opts?.audioFilename ?? sampleFile;
          audioTitle = opts?.audioTitle ?? catalogItem?.title ?? sampleFile;
          const lang = opts?.sampleLang ?? catalogItem?.language ?? 'auto';

          setStepIndex(1);
          setStepLabel('1/3 단계 · 실제 회의 녹음에서 글자와 발언자를 추출하는 중…');
          const form = new FormData();
          form.append('preset_audio', sampleFile);
          form.append('engine', 'faster-whisper');
          form.append('language', lang);
          form.append('diarize', 'true');
          const sttRes = await showcaseApi.sttFile(form, ctrl.signal);
          sttLatencyMs = sttRes.latency_ms;
          diarizationNote = sttRes.diarization_note ?? null;
          speakerCount = sttRes.speakers.length;
          baseUtterances = sttRes.segments.map((seg, i) => ({
            id: i + 1,
            speaker: seg.speaker,
            start_sec: seg.start_sec,
            end_sec: seg.end_sec,
            text: seg.text,
          }));
          if (baseUtterances.length === 0) {
            baseUtterances = sprintUtterances;
          }
        } else {
          baseUtterances = targetScenario === 'ineff-check' ? ineffUtterances : sprintUtterances;
        }

        // Step 2: 발언 의도 분류 + 비효율 패턴 병렬 분석
        setStepIndex(2);
        setStepLabel('2/3 단계 · 발언 의도(결정·약속·질문)와 회의 흐름을 파악하는 중…');
        const [uttRes, ineffRes] = await Promise.all([
          showcaseApi.classifyUtterances(
            { utterances: baseUtterances, mode: 'hybrid' },
            ctrl.signal,
          ),
          showcaseApi.analyzeInefficiency(
            { utterances: baseUtterances, use_semantic: true },
            ctrl.signal,
          ),
        ]);

        // Step 3: 요약·결정사항·할 일 카드 추출
        setStepIndex(3);
        setStepLabel('3/3 단계 · 요약과 할 일 카드를 원래 발언 근거와 함께 정리하는 중…');
        const meetingRes = await showcaseApi.analyzeMeeting(
          { utterances: baseUtterances, mode: 'hybrid' },
          ctrl.signal,
        );

        const enrichedUtterances = baseUtterances.map((u, idx) => {
          const cls = uttRes.items[idx];
          return {
            ...u,
            labelKo: cls?.label_ko,
            confidence: cls?.confidence,
          };
        });

        setResult({
          scenario: targetScenario,
          engine: meetingRes.engine,
          audioUrl,
          downloadUrl,
          audioFilename,
          audioTitle,
          speakerCount,
          diarizationNote,
          sttLatencyMs,
          utterances: enrichedUtterances,
          summary: meetingRes.summary,
          decisions: meetingRes.decisions,
          unresolved: meetingRes.unresolved_issues ?? [],
          nextAgenda: meetingRes.next_agenda ?? [],
          tasks: meetingRes.tasks,
          signals: ineffRes.signals,
          totalLatencyMs: Math.round(performance.now() - t0),
        });
        onRunCompleteRef.current?.();
      } catch (e) {
        if (!isAbortError(e)) {
          setError(e instanceof Error ? e.message : '회의 정리 중 오류가 발생했습니다.');
        }
      } finally {
        busyRef.current = false;
        setBusy(false);
        setStepIndex(0);
      }
    },
    [sampleAudioFiles, sampleAudioCatalog, sprintUtterances, ineffUtterances],
  );

  // QA-02: 첫 화면 "가장 인기 바로 해보기" 클릭 시 1클릭 자동 실행
  useEffect(() => {
    if (autoRunNonce > 0 && autoRunNonce !== lastAutoRunRef.current && sampleAudioFiles.length > 0) {
      lastAutoRunRef.current = autoRunNonce;
      void runPipeline('audio-full');
    }
  }, [autoRunNonce, sampleAudioFiles.length, runPipeline]);

  const runCustomTextOnly = () => {
    const parsed = parseDialogueText(customText);
    if (parsed.length === 0) return;
    void runPipeline('custom', { customLines: parsed });
  };

  const runCustomWithSynthAudio = () => {
    const parsed = parseDialogueText(customText);
    if (parsed.length === 0) return;
    void runPipeline('custom-audio', { customLines: parsed });
  };

  const synthesizeWavOnly = async () => {
    const parsed = parseDialogueText(customText);
    if (parsed.length === 0 || busy || synthBusy) return;
    setSynthBusy(true);
    setError(null);
    try {
      const synth = await showcaseApi.synthMeeting({
        utterances: parsed.map((u) => ({ speaker: u.speaker, text: u.text })),
        filename_hint: 'teamflow_custom_meeting.wav',
      });
      setSynthPreview(synth);
    } catch (e) {
      setError(e instanceof Error ? e.message : '회의 녹음 WAV 파일 생성에 실패했습니다.');
    } finally {
      setSynthBusy(false);
    }
  };

  return (
    <div className="ex-tour">
      <div className="ex-tour__head">
        <div>
          <span className="badge badge--accent">코스 01 · 핵심 체험</span>
          <h1 className="ex-tour__title">회의 녹음을 10초 만에 할 일로 정리하기</h1>
          <p className="ex-tour__sub">
            직접 녹음하지 않아도 됩니다. 아래 체험 카드나{' '}
            <strong>준비된 4종 회의 녹음 파일</strong>을 누르거나, 직접 대본을 써서{' '}
            <strong>가짜 회의 녹음(WAV)</strong>을 바로 만들어 시험해 볼 수 있습니다.
          </p>
        </div>
      </div>

      {/* 원클릭 시나리오 선택 카드 2개 (QA-02: 명확한 실행 버튼 포함) */}
      <div className="ex-scenario-grid">
        <button
          type="button"
          className={`ex-scenario-btn${scenario === 'audio-full' && result ? ' is-selected' : ''}`}
          disabled={busy}
          onClick={() => void runPipeline('audio-full')}
        >
          <div className="row" style={{ justifyContent: 'space-between', width: '100%' }}>
            <span className="badge badge--accent">추천 · 음성 → 할 일 풀코스</span>
            <span className="muted" style={{ fontSize: 12 }}>약 10초</span>
          </div>
          <strong>실제 팀 회의 녹음 듣고 자동 정리하기</strong>
          <span className="muted" style={{ fontSize: 13 }}>
            2명이 나눈 전시 발표 준비 회의를 AI가 받아쓰고, 결정사항과 담당자·마감일까지 자동으로 뽑습니다.
          </span>
          <span className="ex-scenario-cta">▶ 1클릭으로 바로 정리하기</span>
        </button>

        <button
          type="button"
          className={`ex-scenario-btn${scenario === 'ineff-check' && result ? ' is-selected' : ''}`}
          disabled={busy}
          onClick={() => void runPipeline('ineff-check')}
        >
          <div className="row" style={{ justifyContent: 'space-between', width: '100%' }}>
            <span className="badge badge--warn">비효율 회의 진단 체험</span>
            <span className="muted" style={{ fontSize: 12 }}>약 10초</span>
          </div>
          <strong>문제 있는 회의에서 삼천포·반복·미응답 찾기</strong>
          <span className="muted" style={{ fontSize: 13 }}>
            말 반복, 말 겹침, 갑자기 딴소리(어제 먹은 파스타), 답변 없이 끝난 질문을 AI가 자동으로 짚어냅니다.
          </span>
          <span className="ex-scenario-cta">▶ 1클릭으로 진단해 보기</span>
        </button>
      </div>

      {/* 준비된 4종 회의 녹음 파일 선택 · WAV 내려받기 */}
      {sampleAudioCatalog.length > 0 && (
        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <div>
              <strong>녹음 없이 바로 써보는 회의 녹음 샘플 ({sampleAudioCatalog.length}종)</strong>
              <p className="muted" style={{ margin: '4px 0 0', fontSize: 12 }}>
                화자별 목소리가 분리된 실제 WAV 파일입니다. 여기서 바로 분석하거나{' '}
                <strong>WAV 받기</strong>로 저장해 TeamFlow 본체 앱에 올려 테스트할 수 있습니다.
              </p>
            </div>
          </div>
          <div className="ex-sample-grid">
            {sampleAudioCatalog.map((item) => {
              const isSelected =
                scenario === 'audio-full' && activeSample === item.filename && Boolean(result);
              return (
                <div
                  key={item.filename}
                  className={`ex-sample-card${isSelected ? ' is-selected' : ''}`}
                >
                  <div className="row" style={{ justifyContent: 'space-between' }}>
                    <span className="badge badge--accent">{item.speakers}인 회의</span>
                    <span className="mono muted" style={{ fontSize: 11 }}>
                      {item.duration_hint}
                    </span>
                  </div>
                  <strong style={{ fontSize: 14 }}>{item.title}</strong>
                  <p className="muted" style={{ margin: 0, fontSize: 12, lineHeight: 1.45 }}>
                    {item.description}
                  </p>
                  <div className="row" style={{ marginTop: 'auto', paddingTop: 4 }}>
                    <button
                      type="button"
                      className="btn btn--sm btn--primary"
                      disabled={busy}
                      onClick={() =>
                        void runPipeline('audio-full', {
                          sampleFile: item.filename,
                          sampleLang: item.language || 'auto',
                          audioTitle: item.title,
                          downloadUrl: item.download_url,
                          audioFilename: item.filename,
                        })
                      }
                    >
                      ▶ 이 녹음 분석하기
                    </button>
                    <a
                      className="btn btn--sm"
                      href={item.download_url}
                      download={item.filename}
                    >
                      WAV 받기
                    </a>
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* 직접 대본으로 가짜 회의 녹음(WAV) 만들기 / 문장 입력 (접이식) */}
      <details
        className="ex-details"
        open={customOpen}
        onToggle={(e) => setCustomOpen((e.currentTarget as HTMLDetailsElement).open)}
      >
        <summary>
          직접 회의 대본을 써서 가짜 회의 녹음(WAV)을 만들거나 문장으로 시험해 보고 싶다면?
        </summary>
        <div className="ex-details__body">
          <p className="muted" style={{ margin: 0, fontSize: 12 }}>
            <code>이름: 내용</code> 형식으로 여러 명 대사를 적으면 화자마다 목소리 톤을 다르게
            합성한 실제 WAV 녹음 파일을 2~3초 만에 만들어 줍니다. (외부 API 없음 · 완전 로컬)
          </p>
          <label className="field-stack" htmlFor="ex-custom-meeting">
            <span className="field-inline__label">회의 대본 입력 (이름: 내용 형식, 최대 16줄)</span>
            <textarea
              id="ex-custom-meeting"
              className="textarea"
              value={customText}
              disabled={busy || synthBusy}
              onChange={(e) => setCustomText(e.target.value)}
            />
          </label>
          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              disabled={busy || synthBusy || !customText.trim()}
              onClick={runCustomWithSynthAudio}
            >
              이 대사로 회의 녹음(WAV) 만들어 음성 분석하기
            </button>
            <button
              type="button"
              className="btn"
              disabled={busy || synthBusy || !customText.trim()}
              onClick={() => void synthesizeWavOnly()}
            >
              {synthBusy ? 'WAV 합성 중…' : 'WAV 파일만 만들어 내려받기'}
            </button>
            <button
              type="button"
              className="btn"
              disabled={busy || synthBusy || !customText.trim()}
              onClick={runCustomTextOnly}
            >
              글자로만 빠르게 정리하기
            </button>
          </div>

          {synthPreview && (
            <div className="ex-answer-box">
              <div className="row" style={{ justifyContent: 'space-between', marginBottom: 8 }}>
                <div className="row">
                  <span className="badge badge--ok">임의 회의 WAV 생성 완료</span>
                  <span className="badge">화자 {synthPreview.speaker_count}명</span>
                  <span className="badge mono">{synthPreview.duration_sec}초</span>
                </div>
                <a
                  className="btn btn--sm btn--primary"
                  href={synthPreview.download_url}
                  download={synthPreview.filename}
                >
                  WAV 파일 다운로드
                </a>
              </div>
              <audio controls src={synthPreview.audio_url} style={{ width: '100%' }} />
            </div>
          )}
        </div>
      </details>

      {/* QA-02: 실행 전 하단 공백을 채우는 3단계 안내 가이드 */}
      {!busy && !result && !error && (
        <div className="card ex-empty-guide">
          <strong>위 카드나 샘플 녹음 중 하나를 누르면 아래 3가지가 한 화면에 펼쳐집니다</strong>
          <div className="ex-steps">
            <div className="ex-step">① 다중 화자 녹음 받아쓰기 & 발언자 구분</div>
            <div className="ex-step">② 핵심 요약 & 담당자·마감일 할 일 카드</div>
            <div className="ex-step">③ 원래 발언 #번호 클릭 검증 & 오디오 재생</div>
          </div>
        </div>
      )}

      <div role="alert" aria-live="assertive" className="alert-slot">
        {error && <div className="err-box">{error}</div>}
      </div>

      {busy && (
        <div className="card ex-stepper-card">
          <div className="ex-steps" aria-label="분석 진행 단계">
            {[
              { n: 1, title: '1. 회의 녹음 듣기·받아쓰기' },
              { n: 2, title: '2. 발언 의도·흐름 분석' },
              { n: 3, title: '3. 할 일·근거 정리' },
            ].map((st) => (
              <div
                key={st.n}
                className={`ex-step${stepIndex === st.n ? ' is-current' : stepIndex > st.n ? ' is-done' : ''}`}
              >
                {st.title}
              </div>
            ))}
          </div>
          <InferenceLoadingCard
            label={stepLabel || 'AI가 회의를 분석하고 있습니다…'}
            onCancel={() => abortRef.current?.abort()}
          />
        </div>
      )}

      {result && !busy && (
        <div className="ex-meeting-result">
          <div className="ex-result-banner">
            <div className="row">
              <span className="badge badge--ok">
                정리 완료 · 총 {fmtLatency(result.totalLatencyMs)}
              </span>
              <span className="badge">발언 {result.utterances.length}건</span>
              <span className="badge badge--accent">할 일 후보 {result.tasks.length}건</span>
              {result.signals.length > 0 && (
                <span className="badge badge--warn">놓친 점·관찰 {result.signals.length}건</span>
              )}
            </div>
            <span className="muted" style={{ fontSize: 12 }}>
              팁: 오른쪽 <strong>원래 발언 #번호</strong> 버튼을 누르면 왼쪽 대화 원문이 강조됩니다!
            </span>
          </div>

          {result.engine === 'input-guard' && (
            <div className="ex-fallback-banner" role="status">
              <div>
                <strong>입력 내용이 너무 짧거나 기호·이모지만 들어 있습니다</strong>
                <p style={{ margin: '4px 0 0', fontSize: 13 }}>{result.summary}</p>
              </div>
            </div>
          )}

          {result.audioUrl && (
            <div className="card">
              <div className="row" style={{ justifyContent: 'space-between' }}>
                <strong>
                  방금 AI가 들은 회의 녹음
                  {result.audioTitle ? ` · ${result.audioTitle}` : ''}
                </strong>
                <div className="row">
                  {result.sttLatencyMs !== undefined && (
                    <span className="badge mono">
                      음성 받아쓰기 {fmtLatency(result.sttLatencyMs)}
                    </span>
                  )}
                  {result.downloadUrl && (
                    <a
                      className="btn btn--sm"
                      href={result.downloadUrl}
                      download={result.audioFilename || 'teamflow_meeting.wav'}
                    >
                      이 WAV 파일 받기
                    </a>
                  )}
                </div>
              </div>
              <audio ref={audioRef} controls src={result.audioUrl} style={{ width: '100%' }} />
              <span className="muted" style={{ fontSize: 12 }}>
                {result.diarizationNote ||
                  `목소리 특징으로 발언자 ${result.speakerCount ?? 2}명을 자동 구분했습니다 (실제 팀 앱에서는 팀원 이름과 자동 연결됩니다).`}
              </span>
            </div>
          )}

          <div className="grid-2">
            {/* 좌측: 회의 원문 대화창 */}
            <div className="card">
              <div className="row" style={{ justifyContent: 'space-between' }}>
                <strong>1. 회의 원문 대화 + 발언 의도</strong>
                <span className="muted" style={{ fontSize: 12 }}>
                  AI가 각 발언의 의도를 자동 분류했습니다
                </span>
              </div>
              <div className="seg-list" style={{ maxHeight: 520 }}>
                {result.utterances.map((u) => (
                  <div
                    key={u.id}
                    ref={(el) => {
                      if (el) uttRefs.current.set(u.id, el);
                      else uttRefs.current.delete(u.id);
                    }}
                    className={`seg-row${highlightedId === u.id ? ' seg-row--highlight' : ''}`}
                  >
                    <div className="seg-row__head">
                      <div className="row">
                        <span className="ex-speaker-pill">{u.speaker}</span>
                        {u.labelKo && <span className="badge badge--accent">{u.labelKo}</span>}
                      </div>
                      <div className="row" style={{ gap: 6 }}>
                        {result.audioUrl && (
                          <button
                            type="button"
                            className="badge badge--clickable mono"
                            onClick={() => playFromSec(u.start_sec)}
                            title={`${u.start_sec.toFixed(1)}초 구간 재생`}
                          >
                            ▶ {u.start_sec.toFixed(1)}s
                          </button>
                        )}
                        <span className="mono muted">#{u.id}</span>
                      </div>
                    </div>
                    <p className="seg-row__text">{u.text}</p>
                  </div>
                ))}
              </div>
            </div>

            {/* 우측: AI가 정리한 결과 (요약 · 할 일 카드 · 놓친 점) */}
            <div style={{ display: 'grid', gap: 14, alignContent: 'start' }}>
              <div className="card">
                <strong>2. 회의 핵심 요약 & 결정사항</strong>
                <p style={{ margin: 0, lineHeight: 1.6, fontSize: 14 }}>{result.summary}</p>
                {result.decisions.length > 0 && (
                  <div className="sub-section">
                    <span className="field-inline__label">확정된 결정사항</span>
                    <ul className="plain-list">
                      {result.decisions.map((d, idx) => (
                        <li key={idx}>{d}</li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>

              <div className="card">
                <div className="row" style={{ justifyContent: 'space-between' }}>
                  <strong>3. 할 일 보드에 등록될 카드 ({result.tasks.length}건)</strong>
                  <span className="badge badge--ok">사람 확인 후 등록</span>
                </div>
                {result.tasks.length === 0 ? (
                  <p className="muted" style={{ margin: 0, fontSize: 13 }}>
                    이 대화에서는 구체적인 할 일 약속이 나오지 않았습니다.
                  </p>
                ) : (
                  <div style={{ display: 'grid', gap: 10 }}>
                    {result.tasks.map((t, i) => {
                      const assignee = cleanHint(t.assignee_hint);
                      const due = cleanHint(t.due_date_hint);
                      return (
                        <div key={i} className="ex-task-card">
                          <div className="ex-task-card__title">{t.title}</div>
                          <div className="row" style={{ justifyContent: 'space-between' }}>
                            <div className="row">
                              {assignee && <span className="badge">담당: {assignee}</span>}
                              {due && <span className="badge badge--warn">마감: {due}</span>}
                            </div>
                            <div className="row">
                              {t.evidence_ids.map((eid) => (
                                <button
                                  key={eid}
                                  type="button"
                                  className="badge badge--accent badge--clickable"
                                  onClick={() => jumpToEvidence(eid)}
                                >
                                  원래 발언 #{eid} 보기
                                </button>
                              ))}
                            </div>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {result.signals.length > 0 && (
                <div className="card">
                  <strong>4. 회의에서 놓친 점 · 살펴볼 구간 ({result.signals.length}건)</strong>
                  <p className="muted" style={{ margin: 0, fontSize: 12 }}>
                    누구를 평가하려는 것이 아니라, 회의를 더 알차게 만들기 위한 참고 알림입니다.
                  </p>
                  <div style={{ display: 'grid', gap: 8 }}>
                    {result.signals.map((sig, idx) => (
                      <div key={idx} className="seg-row">
                        <div className="seg-row__head">
                          <div className="row">
                            <span className="badge badge--warn">{sig.kind_ko}</span>
                            <span className="badge">{labelEngine(sig.method)}</span>
                          </div>
                          <div className="row">
                            {(sig.utterance_ids ?? []).map((uid) => (
                              <button
                                key={uid}
                                type="button"
                                className="badge badge--clickable mono"
                                onClick={() => jumpToEvidence(uid)}
                              >
                                #{uid} 보기
                              </button>
                            ))}
                          </div>
                        </div>
                        <p className="seg-row__text" style={{ fontSize: 13 }}>
                          {sig.detail}
                        </p>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>

          <div className="ex-next-bar">
            <span>마음에 드셨나요? 다음 코스에서는 실시간 자막과 다국어 번역을 체험해 보세요.</span>
            <button type="button" className="btn btn--primary" onClick={onNextCourse}>
              다음 체험: 실시간 자막 · 번역 해보기 →
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
