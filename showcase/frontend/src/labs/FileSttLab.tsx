import { useEffect, useRef, useState } from 'react';
import {
  isAbortError,
  showcaseApi,
  type SampleAudioItem,
  type SynthMeetingResult,
} from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import { fmtLatency, fmtRtfSpeed, labelEngine, LANGUAGE_OPTIONS } from '../labels.ts';

const MAX_BYTES = 100 * 1024 * 1024;
const ALLOWED_EXT = /\.(wav|mp3|m4a|webm|ogg|flac)$/i;

interface Props {
  sampleAudioFiles: string[];
  sampleAudioCatalog?: SampleAudioItem[];
  onRunComplete: () => void;
  onSendToAnalysis: (
    utterances: Array<{
      id: number;
      speaker: string;
      text: string;
      start_sec: number;
      end_sec: number;
    }>,
  ) => void;
}

const DEFAULT_SYNTH_SCRIPT =
  '김민수: 오늘 회의에서는 다음 주 월요일까지 프로토타입 시연 준비를 끝내기로 결정했습니다.\n이하늘: 네, 제가 목요일까지 발표 슬라이드와 데모 시나리오 문서를 작성해서 공유하겠습니다.\n박서연: 그럼 저는 금요일 오전까지 장비 점검과 테스트 녹음 파일 정리를 맡아서 진행하겠습니다.';

export function FileSttLab({
  sampleAudioFiles,
  sampleAudioCatalog = [],
  onRunComplete,
  onSendToAnalysis,
}: Props) {
  const [file, setFile] = useState<File | null>(null);
  const [presetAudio, setPresetAudio] = useState(sampleAudioFiles[0] ?? '');
  const [engine, setEngine] = useState<'faster-whisper' | 'qwen3'>('faster-whisper');
  const [language, setLanguage] = useState('auto');
  const [diarize, setDiarize] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<Awaited<ReturnType<typeof showcaseApi.sttFile>> | null>(
    null,
  );
  const [audioUrl, setAudioUrl] = useState<string | null>(null);
  const [audioIsBlob, setAudioIsBlob] = useState(false);
  const [synthScript, setSynthScript] = useState(DEFAULT_SYNTH_SCRIPT);
  const [synthBusy, setSynthBusy] = useState(false);
  const [synthAudio, setSynthAudio] = useState<SynthMeetingResult | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const blobUrlRef = useRef<string | null>(null);

  useEffect(() => {
    if (!presetAudio && sampleAudioFiles[0]) {
      setPresetAudio(sampleAudioFiles[0]);
    }
  }, [presetAudio, sampleAudioFiles]);

  // SCFE-006: 언마운트 시 ObjectURL 메모리 누수 정리 + 진행 중 요청 취소
  useEffect(
    () => () => {
      abortRef.current?.abort();
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = null;
      }
    },
    [],
  );

  const pickFile = (picked: File | null) => {
    setError(null);
    if (picked) {
      if (!ALLOWED_EXT.test(picked.name)) {
        setError('지원하지 않는 파일 형식입니다 (WAV · MP3 · M4A · WebM · OGG · FLAC).');
        return;
      }
      if (picked.size === 0) {
        setError('비어 있는 오디오 파일입니다.');
        return;
      }
      if (picked.size > MAX_BYTES) {
        setError('오디오 파일 크기가 100MB 상한을 초과했습니다.');
        return;
      }
    }
    if (blobUrlRef.current) {
      URL.revokeObjectURL(blobUrlRef.current);
      blobUrlRef.current = null;
    }
    setFile(picked);
    if (picked) {
      const nextUrl = URL.createObjectURL(picked);
      blobUrlRef.current = nextUrl;
      setAudioUrl(nextUrl);
      setAudioIsBlob(true);
    } else {
      setAudioUrl(null);
      setAudioIsBlob(false);
    }
  };

  const runStt = async (opts?: { useSample?: string; synth?: SynthMeetingResult }) => {
    if (busy) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setBusy(true);
    setError(null);
    try {
      const form = new FormData();
      if (opts?.synth) {
        form.append('synth_audio_id', opts.synth.audio_id);
        if (blobUrlRef.current) {
          URL.revokeObjectURL(blobUrlRef.current);
          blobUrlRef.current = null;
        }
        setFile(null);
        setAudioUrl(opts.synth.audio_url);
        setAudioIsBlob(false);
      } else if (opts?.useSample) {
        form.append('preset_audio', opts.useSample);
        // SCFE-006: 샘플 오디오도 구간 클릭 재생이 가능하도록 <audio> 연결
        if (blobUrlRef.current) {
          URL.revokeObjectURL(blobUrlRef.current);
          blobUrlRef.current = null;
        }
        setFile(null);
        setAudioUrl(showcaseApi.sampleAudioUrl(opts.useSample));
        setAudioIsBlob(false);
      } else if (file) {
        form.append('file', file);
      } else if (presetAudio) {
        form.append('preset_audio', presetAudio);
        if (!audioIsBlob) {
          setAudioUrl(showcaseApi.sampleAudioUrl(presetAudio));
        }
      } else {
        throw new Error('오디오 파일을 선택하거나 샘플을 실행해 주세요.');
      }
      form.append('engine', engine);
      form.append('language', language);
      form.append('diarize', String(diarize));
      const res = await showcaseApi.sttFile(form, ctrl.signal);
      setResult(res);
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : '텍스트 변환에 실패했습니다.');
    } finally {
      if (abortRef.current === ctrl) {
        abortRef.current = null;
      }
      setBusy(false);
    }
  };

  const handleSynthesize = async (runImmediately: boolean) => {
    if (synthBusy || busy) return;
    const utterances = synthScript
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean)
      .map((line, i) => {
        const m = line.match(/^([가-힣a-zA-Z0-9_\s]{1,18})\s*[:：]\s*(.+)$/);
        return {
          speaker: m ? m[1]!.trim() : `참여자 ${i + 1}`,
          text: m ? m[2]!.trim() : line,
        };
      });
    if (utterances.length === 0) {
      setError('음성으로 만들 회의 대사를 한 줄 이상 입력해 주세요.');
      return;
    }
    if (utterances.length > 16) {
      setSynthAudio(null);
      setError(`회의 녹음 합성은 최대 16줄까지만 지원합니다 (현재 ${utterances.length}줄).`);
      return;
    }
    setSynthBusy(true);
    setError(null);
    try {
      const created = await showcaseApi.synthMeeting({
        utterances,
        filename_hint: 'teamflow_test_meeting.wav',
      });
      setSynthAudio(created);
      if (runImmediately) {
        setSynthBusy(false);
        await runStt({ synth: created });
        return;
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : '회의 녹음 WAV 합성에 실패했습니다.');
    } finally {
      setSynthBusy(false);
    }
  };

  const selectedSampleMeta = sampleAudioCatalog.find((c) => c.filename === presetAudio);
  const synthLineCount = synthScript
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean).length;
  const synthTooManyLines = synthLineCount > 16;

  const jumpTo = (sec: number) => {
    if (!audioRef.current) return;
    audioRef.current.currentTime = Math.max(0, sec);
    void audioRef.current.play().catch(() => undefined);
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">음성 파일 텍스트 변환 · 발언자 구분</h1>
          <p className="stage__sub">오디오 업로드 → 로컬 GPU 텍스트 추출과 발언자 자동 구분</p>
        </div>
        {result && (
          <div className="row">
            {result.segments.length > 0 && (
              <a
                className="btn btn--sm"
                href={`/api/showcase/runs/${result.run_id}/export?fmt=srt`}
                download={`${result.run_id}.srt`}
              >
                자막 파일 (.srt)
              </a>
            )}
            <a
              className="btn btn--sm"
              href={`/api/showcase/runs/${result.run_id}/export?fmt=md`}
              download={`${result.run_id}.md`}
            >
              문서 파일 (.md)
            </a>
            <a
              className="btn btn--sm"
              href={`/api/showcase/runs/${result.run_id}/export?fmt=json`}
              download={`${result.run_id}.json`}
            >
              JSON
            </a>
            {result.segments.length > 0 && (
              <button
                type="button"
                className="btn btn--primary btn--sm"
                onClick={() =>
                  onSendToAnalysis(
                    result.segments.map((s) => ({
                      id: s.seq + 1,
                      speaker: s.speaker,
                      text: s.text,
                      start_sec: s.start_sec,
                      end_sec: s.end_sec,
                    })),
                  )
                }
              >
                회의 분석으로 보내기 →
              </button>
            )}
          </div>
        )}
      </div>

      <div className="card">
        <input
          ref={inputRef}
          type="file"
          hidden
          accept=".wav,.mp3,.m4a,.webm,.ogg,.flac"
          onChange={(e) => {
            pickFile(e.target.files?.[0] ?? null);
            e.target.value = '';
          }}
        />
        <button
          type="button"
          className="dropzone"
          onClick={() => inputRef.current?.click()}
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault();
            const f = e.dataTransfer.files?.[0] ?? null;
            if (f) pickFile(f);
          }}
        >
          <strong>{file ? file.name : '오디오 파일을 끌어놓거나 클릭하여 선택'}</strong>
          <span className="muted" style={{ fontSize: 12 }}>
            WAV · MP3 · M4A · WebM · OGG · FLAC (최대 100MB)
          </span>
        </button>

        <div className="row">
          <label className="field-inline" htmlFor="stt-engine">
            <span className="field-inline__label">인식 엔진</span>
            <select
              id="stt-engine"
              className="select"
              value={engine}
              onChange={(e) => setEngine(e.target.value as 'faster-whisper' | 'qwen3')}
            >
              <option value="faster-whisper">faster-whisper turbo (초고속)</option>
              <option value="qwen3">Qwen3-ASR-1.7B (한국어 정밀)</option>
            </select>
          </label>

          <label className="field-inline" htmlFor="stt-lang">
            <span className="field-inline__label">음성 언어</span>
            <select
              id="stt-lang"
              className="select"
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
            >
              <option value="auto">자동 감지</option>
              {LANGUAGE_OPTIONS.map((l) => (
                <option key={l.code} value={l.code}>
                  {l.label}
                </option>
              ))}
            </select>
          </label>

          <label className="row touch-check-label" style={{ gap: 8, fontSize: 13 }}>
            <input type="checkbox" checked={diarize} onChange={(e) => setDiarize(e.target.checked)} />
            발언자 자동 구분
          </label>

          <button
            type="button"
            className="btn btn--primary"
            disabled={busy || (!file && !presetAudio)}
            onClick={() => void runStt()}
          >
            {busy ? '변환 중…' : '텍스트 변환 실행'}
          </button>
        </div>

        {sampleAudioFiles.length > 0 && (
          <div className="ex-sample-bar">
            <label className="field-inline" htmlFor="stt-sample-select" style={{ flex: '1 1 240px' }}>
              <span className="field-inline__label">내장 회의 녹음 샘플</span>
              <select
                id="stt-sample-select"
                className="select"
                style={{ width: '100%' }}
                value={presetAudio}
                disabled={busy}
                onChange={(e) => setPresetAudio(e.target.value)}
              >
                {(sampleAudioCatalog.length > 0
                  ? sampleAudioCatalog
                  : sampleAudioFiles.map((fn) => ({
                      filename: fn,
                      title: fn,
                      speakers: 2,
                      duration_hint: '',
                      download_url: showcaseApi.sampleAudioDownloadUrl(fn),
                    }))
                ).map((item) => (
                  <option key={item.filename} value={item.filename}>
                    {item.title}
                    {item.duration_hint ? ` · ${item.duration_hint}` : ''}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              className="btn btn--sm"
              disabled={busy || !presetAudio}
              onClick={() => void runStt({ useSample: presetAudio })}
            >
              선택 샘플 바로 변환
            </button>
            {presetAudio && (
              <a
                className="btn btn--sm"
                href={
                  selectedSampleMeta?.download_url ?? showcaseApi.sampleAudioDownloadUrl(presetAudio)
                }
                download={presetAudio}
              >
                샘플 WAV 받기
              </a>
            )}
          </div>
        )}

        {audioUrl && <audio ref={audioRef} controls src={audioUrl} style={{ width: '100%' }} />}
        <div role="alert" aria-live="assertive" className="alert-slot">
          {error && <div className="err-box">{error}</div>}
        </div>
      </div>

      {/* 임의 회의 녹음(WAV) 즉석 합성기 */}
      <details className="ex-details">
        <summary>녹음 파일이 없다면? 임의 회의 녹음(WAV) 직접 만들어 테스트하기</summary>
        <div className="ex-details__body">
          <p className="muted" style={{ margin: 0, fontSize: 12 }}>
            <code>이름: 내용</code> 형식으로 대본을 적으면 화자마다 목소리 톤을 분리한 16kHz WAV
            파일을 2~3초 만에 오프라인 합성합니다. 다운로드해 TeamFlow 본체 앱에 올려 테스트할 수도
            있습니다.
          </p>
          <label className="field-stack" htmlFor="stt-synth-script">
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <span className="field-inline__label">임의 회의 대본 (한국어/영어 지원)</span>
              <span className={`badge mono ${synthTooManyLines ? 'badge--warn' : ''}`}>
                현재 {synthLineCount} / 최대 16줄
              </span>
            </div>
            <textarea
              id="stt-synth-script"
              className="textarea"
              value={synthScript}
              disabled={busy || synthBusy}
              onChange={(e) => setSynthScript(e.target.value)}
            />
          </label>
          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              disabled={busy || synthBusy || !synthScript.trim() || synthTooManyLines}
              onClick={() => void handleSynthesize(true)}
            >
              {synthBusy ? 'WAV 합성 중…' : '가짜 회의 WAV 만들고 바로 텍스트 변환'}
            </button>
            <button
              type="button"
              className="btn"
              disabled={busy || synthBusy || !synthScript.trim() || synthTooManyLines}
              onClick={() => void handleSynthesize(false)}
            >
              WAV 파일만 생성
            </button>
          </div>

          {synthAudio && (
            <div className="ex-answer-box">
              <div className="row" style={{ justifyContent: 'space-between', marginBottom: 8 }}>
                <div className="row">
                  <span className="badge badge--ok">합성 WAV 준비됨</span>
                  <span className="badge">화자 {synthAudio.speaker_count}명</span>
                  <span className="badge mono">{synthAudio.duration_sec}초</span>
                </div>
                <div className="row">
                  <button
                    type="button"
                    className="btn btn--sm btn--primary"
                    disabled={busy}
                    onClick={() => void runStt({ synth: synthAudio })}
                  >
                    이 WAV 변환 실행
                  </button>
                  <a
                    className="btn btn--sm"
                    href={synthAudio.download_url}
                    download={synthAudio.filename}
                  >
                    WAV 다운로드
                  </a>
                </div>
              </div>
              <audio controls src={synthAudio.audio_url} style={{ width: '100%' }} />
            </div>
          )}
        </div>
      </details>

      {busy && (
        <InferenceLoadingCard
          label="오디오 텍스트 변환 중…"
          onCancel={() => abortRef.current?.abort()}
        />
      )}

      {result && !busy && (
        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <div className="row">
              <span className="badge badge--accent">{labelEngine(result.engine)}</span>
              <span className="badge mono">{result.duration_sec}초 오디오</span>
              <span
                className={`badge mono ${
                  result.rtf < 1 ? 'badge--ok' : result.rtf <= 2 ? 'badge--warn' : 'badge--danger'
                }`}
                title="RTF(실시간 대비 처리 비율): 1.0 미만이면 오디오 길이보다 빠르게 처리됨"
              >
                {fmtLatency(result.latency_ms)} · {fmtRtfSpeed(result.rtf)}
              </span>
              <span className="badge">발언자 {result.speakers.length}명</span>
            </div>
          </div>

          {diarize && !result.diarization_used && (
            <p className="muted" style={{ margin: 0, fontSize: 12 }}>
              {result.diarization_note ||
                '발언자 분리 모델이 비활성화되어 단일 발언자로 표시되었습니다.'}
            </p>
          )}

          {result.segments.length === 0 ? (
            <p className="muted" style={{ margin: 0, fontSize: 13 }}>
              인식된 음성 발언 구간이 없습니다. 오디오에 말소리가 포함되어 있는지 확인해 주세요.
            </p>
          ) : (
            <div className="seg-list">
              {result.segments.map((seg) =>
                audioUrl ? (
                  <button
                    key={seg.seq}
                    type="button"
                    className="seg-row seg-row--btn"
                    onClick={() => jumpTo(seg.start_sec)}
                    aria-label={`${seg.speaker} ${seg.start_sec.toFixed(1)}초 구간 재생`}
                  >
                    <div className="seg-row__head">
                      <span className="badge badge--accent">{seg.speaker}</span>
                      <span className="mono muted">
                        {seg.start_sec.toFixed(1)}s – {seg.end_sec.toFixed(1)}s · 신뢰도{' '}
                        {Math.round(seg.confidence * 100)}%
                      </span>
                    </div>
                    <p className="seg-row__text">{seg.text}</p>
                  </button>
                ) : (
                  <div key={seg.seq} className="seg-row">
                    <div className="seg-row__head">
                      <span className="badge badge--accent">{seg.speaker}</span>
                      <span className="mono muted">
                        {seg.start_sec.toFixed(1)}s – {seg.end_sec.toFixed(1)}s · 신뢰도{' '}
                        {Math.round(seg.confidence * 100)}%
                      </span>
                    </div>
                    <p className="seg-row__text">{seg.text}</p>
                  </div>
                ),
              )}
            </div>
          )}
        </div>
      )}
    </>
  );
}
