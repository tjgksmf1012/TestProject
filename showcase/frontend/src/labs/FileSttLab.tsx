import { useRef, useState } from 'react';
import { showcaseApi } from '../api.ts';

interface Props {
  sampleAudioFiles: string[];
  onRunComplete: () => void;
  onSendToAnalysis: (utterances: Array<{ id: number; speaker: string; text: string; start_sec: number; end_sec: number }>) => void;
}

export function FileSttLab({ sampleAudioFiles, onRunComplete, onSendToAnalysis }: Props) {
  const [file, setFile] = useState<File | null>(null);
  const [presetAudio, setPresetAudio] = useState(sampleAudioFiles[0] ?? '');
  const [engine, setEngine] = useState<'faster-whisper' | 'qwen3'>('faster-whisper');
  const [language, setLanguage] = useState('auto');
  const [diarize, setDiarize] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<Awaited<ReturnType<typeof showcaseApi.sttFile>> | null>(null);
  const [audioUrl, setAudioUrl] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const pickFile = (picked: File | null) => {
    setFile(picked);
    if (audioUrl) URL.revokeObjectURL(audioUrl);
    setAudioUrl(picked ? URL.createObjectURL(picked) : null);
  };

  const runStt = async (useSample?: string) => {
    setBusy(true);
    setError(null);
    try {
      const form = new FormData();
      if (useSample) {
        form.append('preset_audio', useSample);
      } else if (file) {
        form.append('file', file);
      } else if (presetAudio) {
        form.append('preset_audio', presetAudio);
      } else {
        throw new Error('오디오 파일을 선택하거나 샘플을 실행해 주세요.');
      }
      form.append('engine', engine);
      form.append('language', language);
      form.append('diarize', String(diarize));
      const res = await showcaseApi.sttFile(form);
      setResult(res);
      onRunComplete();
    } catch (e) {
      setError(e instanceof Error ? e.message : '전사에 실패했습니다.');
    } finally {
      setBusy(false);
    }
  };

  const jumpTo = (sec: number) => {
    if (!audioRef.current) return;
    audioRef.current.currentTime = Math.max(0, sec);
    void audioRef.current.play().catch(() => undefined);
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">음성 파일 전사 · 화자분리</h1>
          <p className="stage__sub">오디오 업로드 → 로컬 RTX 4090 텍스트 추출 + 화자 자동 구분</p>
        </div>
        {result && (
          <div className="row">
            <a className="btn btn--sm" href={`/api/showcase/runs/${result.run_id}/export?fmt=srt`}>
              SRT
            </a>
            <a className="btn btn--sm" href={`/api/showcase/runs/${result.run_id}/export?fmt=md`}>
              Markdown
            </a>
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
          </div>
        )}
      </div>

      <div className="card">
        <div
          className="dropzone"
          onClick={() => inputRef.current?.click()}
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault();
            const f = e.dataTransfer.files?.[0] ?? null;
            if (f) pickFile(f);
          }}
        >
          <input
            ref={inputRef}
            type="file"
            hidden
            accept=".wav,.mp3,.m4a,.webm,.ogg,.flac"
            onChange={(e) => pickFile(e.target.files?.[0] ?? null)}
          />
          <strong>{file ? file.name : '오디오 파일을 끌어놓거나 클릭하여 선택'}</strong>
          <span className="muted" style={{ fontSize: 12 }}>
            WAV · MP3 · M4A · WebM · OGG (최대 100MB)
          </span>
        </div>

        <div className="row">
          <select
            className="select"
            aria-label="전사 엔진"
            value={engine}
            onChange={(e) => setEngine(e.target.value as 'faster-whisper' | 'qwen3')}
          >
            <option value="faster-whisper">faster-whisper large-v3-turbo (초고속)</option>
            <option value="qwen3">Qwen3-ASR-1.7B (한국어 정밀)</option>
          </select>

          <select
            className="select"
            aria-label="음성 언어"
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
          >
            <option value="auto">자동 감지</option>
            <option value="ko">한국어</option>
            <option value="en">English</option>
            <option value="ja">日本語</option>
            <option value="zh">中文</option>
          </select>

          <label className="row" style={{ gap: 6, fontSize: 13 }}>
            <input type="checkbox" checked={diarize} onChange={(e) => setDiarize(e.target.checked)} />
            화자분리 (pyannote 3.1)
          </label>

          <button
            type="button"
            className="btn btn--primary"
            disabled={busy || (!file && !presetAudio)}
            onClick={() => void runStt()}
          >
            {busy ? '전사 중…' : '전사 실행'}
          </button>

          {sampleAudioFiles.length > 0 && (
            <button
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => {
                setPresetAudio(sampleAudioFiles[0]!);
                void runStt(sampleAudioFiles[0]!);
              }}
            >
              샘플 오디오 실행
            </button>
          )}
        </div>

        {audioUrl && <audio ref={audioRef} controls src={audioUrl} style={{ width: '100%' }} />}
        {error && <div className="err-box">{error}</div>}
      </div>

      {result && (
        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <div className="row">
              <span className="badge badge--accent">{result.engine}</span>
              <span className="badge mono">{result.duration_sec}s 오디오</span>
              <span className="badge badge--ok mono">{result.latency_ms}ms (RTF {result.rtf})</span>
              <span className="badge">화자 {result.speakers.length}명</span>
            </div>
          </div>

          <div className="seg-list">
            {result.segments.map((seg) => (
              <div
                key={seg.seq}
                className="seg-row"
                style={{ cursor: audioUrl ? 'pointer' : 'default' }}
                onClick={() => jumpTo(seg.start_sec)}
              >
                <div className="seg-row__head">
                  <span className="badge badge--accent">{seg.speaker}</span>
                  <span className="mono muted">
                    {seg.start_sec.toFixed(1)}s – {seg.end_sec.toFixed(1)}s · 신뢰도{' '}
                    {Math.round(seg.confidence * 100)}%
                  </span>
                </div>
                <p className="seg-row__text">{seg.text}</p>
              </div>
            ))}
          </div>
        </div>
      )}
    </>
  );
}
