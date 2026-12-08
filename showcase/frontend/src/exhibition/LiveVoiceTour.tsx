import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { isAbortError, showcaseApi } from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import { fmtLatencyTransparent, labelEngine } from '../labels.ts';

interface LiveVoiceTourProps {
  onRunComplete?: () => void;
  onNextCourse: () => void;
}

interface LiveEntry {
  segmentId: string;
  text: string;
  translated: string;
  isFinal: boolean;
}

const TARGET_CHIPS = [
  { code: 'en', label: '영어', sub: 'English' },
  { code: 'ja', label: '일본어', sub: '日本語' },
  { code: 'zh', label: '중국어', sub: '中文' },
  { code: 'es', label: '스페인어', sub: 'Español' },
] as const;

const READ_PROMPTS = [
  '이번 주 금요일까지 발표 자료를 완성해서 팀에 공유할게요.',
  '팀플로우 할 일 보드에 새 업무를 등록해 주세요.',
  '다음 회의는 수요일 오후 두 시에 시작하겠습니다.',
];

const TEXT_PRESETS: ReadonlyArray<{
  title: string;
  sourceLang: string;
  targetLang: string;
  text: string;
  glossary: Record<string, string>;
}> = [
  {
    title: '팀 회의 문장 → 영어 (EN)',
    sourceLang: 'ko',
    targetLang: 'en',
    text: '이번 주 금요일까지 팀플로우 실시간 자막 기능과 칸반 보드 연동을 마무리하겠습니다.',
    glossary: { 팀플로우: 'TeamFlow', 칸반: 'Kanban' },
  },
  {
    title: '업무 확인 안내 → 일본어 (JA)',
    sourceLang: 'ko',
    targetLang: 'ja',
    text: '회의에서 나온 할 일 후보는 팀원의 최종 확인 후에만 칸반 보드에 등록됩니다.',
    glossary: { '칸반 보드': 'カンバンボード', 팀플로우: 'TeamFlow' },
  },
  {
    title: '다국어 협업 공지 → 중국어 (ZH)',
    sourceLang: 'ko',
    targetLang: 'zh',
    text: '외부 유료 서버 없이 이 컴퓨터 안에서 팀플로우 실시간 자막과 번역을 처리합니다.',
    glossary: { 팀플로우: 'TeamFlow', 칸반: 'Kanban' },
  },
  {
    title: '발표 일정 공지 → 스페인어 (ES)',
    sourceLang: 'ko',
    targetLang: 'es',
    text: '이번 주 금요일까지 팀플로우 발표 자료와 칸반 보드 정리를 마무리하겠습니다.',
    glossary: { 팀플로우: 'TeamFlow', 칸반: 'Kanban' },
  },
];

const DEFAULT_GLOSSARY_BY_LANG: Record<string, Record<string, string>> = {
  en: { 팀플로우: 'TeamFlow', 칸반: 'Kanban' },
  ja: { 팀플로우: 'TeamFlow', '칸반 보드': 'カンバンボード', 칸반: 'カンバン' },
  zh: { 팀플로우: 'TeamFlow', 칸반: 'Kanban' },
  es: { 팀플로우: 'TeamFlow', 칸반: 'Kanban' },
};

function resolveActiveGlossaryValues(text: string, glossary: Record<string, string>): string[] {
  const entries = Object.entries(glossary).sort((a, b) => b[0].length - a[0].length);
  const matched: Array<[string, string]> = [];
  for (const [k, v] of entries) {
    if (!text.includes(k)) continue;
    if (matched.some(([prevK]) => prevK !== k && prevK.includes(k))) continue;
    matched.push([k, v]);
  }
  const source = matched.length > 0 ? matched : entries;
  return Array.from(new Set(source.map(([, v]) => v).filter((v) => v.trim().length >= 2))).sort(
    (a, b) => b.length - a.length,
  );
}

function highlightTerms(text: string, terms: string[]) {
  const unique = Array.from(new Set(terms.map((t) => t.trim()).filter((t) => t.length >= 2))).sort(
    (a, b) => b.length - a.length,
  );
  if (unique.length === 0) return text;
  const escaped = unique.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  const re = new RegExp(`(${escaped.join('|')})`, 'gi');
  const parts = text.split(re);
  return parts.map((part, idx) => {
    const matched = unique.some((t) => t.toLowerCase() === part.toLowerCase());
    return matched ? (
      <mark key={idx} className="ex-gloss-hit">
        {part}
      </mark>
    ) : (
      <Fragment key={idx}>{part}</Fragment>
    );
  });
}

function downsample16k(input: Float32Array, sampleRate: number): Int16Array {
  if (sampleRate === 16000) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i += 1) {
      const v = Math.max(-1, Math.min(1, input[i] ?? 0));
      out[i] = v < 0 ? Math.round(v * 32768) : Math.round(v * 32767);
    }
    return out;
  }
  const ratio = sampleRate / 16000;
  const len = Math.max(1, Math.round(input.length / ratio));
  const out = new Int16Array(len);
  for (let i = 0; i < len; i += 1) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let cnt = 0;
    for (let j = start; j < end; j += 1) {
      sum += input[j] ?? 0;
      cnt += 1;
    }
    const v = Math.max(-1, Math.min(1, cnt > 0 ? sum / cnt : (input[start] ?? 0)));
    out[i] = v < 0 ? Math.round(v * 32768) : Math.round(v * 32767);
  }
  return out;
}

export function LiveVoiceTour({ onRunComplete, onNextCourse }: LiveVoiceTourProps) {
  const [subTab, setSubTab] = useState<'mic' | 'text'>('mic');
  const [targetLang, setTargetLang] = useState<string>('en');

  // Mic live caption state
  const [running, setRunning] = useState(false);
  const [starting, setStarting] = useState(false);
  const [wsConnected, setWsConnected] = useState(false);
  const [micFallbackNotice, setMicFallbackNotice] = useState<string | null>(null);
  const [entries, setEntries] = useState<LiveEntry[]>([]);
  const wsRef = useRef<WebSocket | null>(null);
  const ctxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const startingRef = useRef(false);
  const hadFinalRef = useRef(false);
  const onRunCompleteRef = useRef(onRunComplete);
  onRunCompleteRef.current = onRunComplete;

  // Text translation state
  const [textInput, setTextInput] = useState(TEXT_PRESETS[0]!.text);
  const [textGlossary, setTextGlossary] = useState<Record<string, string>>(TEXT_PRESETS[0]!.glossary);
  const [trBusy, setTrBusy] = useState(false);
  const [trError, setTrError] = useState<string | null>(null);
  const [trResult, setTrResult] = useState<{
    translated_text: string;
    effective_engine: string;
    latency_ms: number;
    cached?: boolean;
  } | null>(null);
  const [compareResults, setCompareResults] = useState<Array<{
    effective_engine: string;
    translated_text: string;
    latency_ms: number;
    cached?: boolean;
  }> | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const trBusyRef = useRef(false);

  const stopMic = useCallback(() => {
    startingRef.current = false;
    setStarting(false);
    if (ctxRef.current) {
      void ctxRef.current.close().catch(() => undefined);
      ctxRef.current = null;
    }
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    const ws = wsRef.current;
    wsRef.current = null;
    if (ws) {
      try {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'flush' }));
          window.setTimeout(() => {
            try {
              ws.close(1000, 'user_stop');
            } catch {
              /* ignore */
            }
          }, 250);
        } else {
          ws.close();
        }
      } catch {
        /* ignore */
      }
    }
    if (hadFinalRef.current) {
      onRunCompleteRef.current?.();
      hadFinalRef.current = false;
    }
    setWsConnected(false);
    setRunning(false);
  }, []);

  useEffect(() => {
    return () => {
      stopMic();
      abortRef.current?.abort();
    };
  }, [stopMic]);

  const startMic = async () => {
    if (startingRef.current || running) return;
    startingRef.current = true;
    setStarting(true);
    setMicFallbackNotice(null);
    hadFinalRef.current = false;

    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error('NO_MIC_SUPPORT');
      }
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      streamRef.current = stream;

      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const qs = new URLSearchParams({
        source_lang: 'ko',
        target_lang: targetLang,
        asr_engine: 'faster-whisper',
        translation_engine: 'qwen',
      });
      const ws = new WebSocket(`${proto}//${window.location.host}/api/showcase/ws/live-caption?${qs}`);
      wsRef.current = ws;
      ws.onopen = () => setWsConnected(true);
      ws.onclose = () => setWsConnected(false);
      ws.onerror = () => setWsConnected(false);

      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(String(ev.data)) as {
            type?: string;
            segment_id?: string;
            text?: string;
            translations?: Record<string, string>;
          };
          if (msg.type === 'caption.config.ack') {
            setWsConnected(true);
            return;
          }
          if (msg.type === 'caption.partial' || msg.type === 'caption.final') {
            const isFinal = msg.type === 'caption.final';
            if (isFinal) hadFinalRef.current = true;
            const entry: LiveEntry = {
              segmentId: msg.segment_id || `s-${Date.now()}`,
              text: msg.text || '',
              translated: msg.translations?.[targetLang] || '',
              isFinal,
            };
            setEntries((prev) => {
              const idx = prev.findIndex((p) => p.segmentId === entry.segmentId);
              if (idx !== -1) {
                const copy = prev.slice();
                copy[idx] = entry;
                return copy;
              }
              return [...prev.slice(-30), entry];
            });
          }
        } catch {
          /* ignore */
        }
      };

      const ctx = new AudioContext();
      ctxRef.current = ctx;
      if (ctx.state === 'suspended') await ctx.resume();
      const src = ctx.createMediaStreamSource(stream);
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      const zeroGain = ctx.createGain();
      zeroGain.gain.value = 0;
      let queue: Int16Array[] = [];
      let samples = 0;
      proc.onaudioprocess = (e) => {
        if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return;
        const pcm = downsample16k(e.inputBuffer.getChannelData(0), ctx.sampleRate);
        queue.push(pcm);
        samples += pcm.length;
        if (samples >= 4000) {
          const merged = new Int16Array(samples);
          let off = 0;
          for (const c of queue) {
            merged.set(c, off);
            off += c.length;
          }
          queue = [];
          samples = 0;
          wsRef.current.send(merged.buffer);
        }
      };
      src.connect(proc);
      proc.connect(zeroGain);
      zeroGain.connect(ctx.destination);

      startingRef.current = false;
      setStarting(false);
      setRunning(true);
    } catch (e) {
      const msg = e instanceof Error ? `${e.name} ${e.message}`.toLowerCase() : '';
      if (msg.includes('notfound') || msg.includes('device not found') || msg.includes('no_mic')) {
        setMicFallbackNotice(
          '현재 PC에 마이크가 연결되어 있지 않습니다. 지금 바로 버튼 한 번으로 “텍스트 번역 비교 체험”을 해 보세요!',
        );
      } else if (msg.includes('permission') || msg.includes('notallowed')) {
        setMicFallbackNotice(
          '마이크 권한이 꺼져 있습니다. 권한을 허용하거나, 버튼 한 번으로 마이크 없이 번역 체험을 해 보세요!',
        );
      } else {
        setMicFallbackNotice(
          '마이크를 연결할 수 없습니다. 마이크 없이 바로 체험할 수 있는 텍스트 번역 모드로 전환해 보세요!',
        );
      }
      stopMic();
    }
  };

  const runTextPreset = async (
    text: string,
    tLang: string,
    glossary: Record<string, string>,
    compare = false,
  ) => {
    if (trBusyRef.current || !text.trim()) return;
    trBusyRef.current = true;
    setTrBusy(true);
    setTrError(null);
    setTrResult(null);
    setCompareResults(null);
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      if (compare) {
        const res = await showcaseApi.translateCompare(
          {
            text,
            source_lang: 'ko',
            target_lang: tLang,
            engines: ['qwen', 'nllb'],
            glossary,
          },
          ctrl.signal,
        );
        setCompareResults(res.results);
      } else {
        const res = await showcaseApi.translate(
          {
            text,
            source_lang: 'ko',
            target_lang: tLang,
            engine: 'qwen',
            glossary,
          },
          ctrl.signal,
        );
        setTrResult(res);
      }
      onRunCompleteRef.current?.();
    } catch (e) {
      if (!isAbortError(e)) {
        setTrError(e instanceof Error ? e.message : '번역에 실패했습니다.');
      }
    } finally {
      trBusyRef.current = false;
      setTrBusy(false);
    }
  };

  const latest = entries[entries.length - 1] ?? null;
  const glossaryValues = resolveActiveGlossaryValues(textInput, textGlossary);

  return (
    <div className="ex-tour">
      <div className="ex-tour__head">
        <div>
          <span className="badge badge--accent">코스 02 · 실시간 음성 · 다국어</span>
          <h1 className="ex-tour__title">말하면 바로 뜨는 실시간 자막 · 외국어 번역</h1>
          <p className="ex-tour__sub">
            마이크에 한국어로 말하면 1초 만에 자막과 외국어 번역이 뜹니다. 주변이 시끄럽거나 마이크가 없다면 버튼 한 번으로 텍스트 번역 비교를 체험해 보세요.
          </p>
        </div>
      </div>

      {/* 2-모드 전환 스위치 */}
      <div className="ex-mode-tabs" role="tablist" aria-label="체험 방식 선택">
        <button
          type="button"
          role="tab"
          aria-selected={subTab === 'mic'}
          className={`ex-mode-tab${subTab === 'mic' ? ' is-active' : ''}`}
          onClick={() => setSubTab('mic')}
        >
          마이크로 직접 말해 보기 (Live Mic)
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={subTab === 'text'}
          className={`ex-mode-tab${subTab === 'text' ? ' is-active' : ''}`}
          onClick={() => {
            stopMic();
            setSubTab('text');
          }}
        >
          조용한 체험: 버튼 눌러 AI 번역 비교 (No Mic · Compare)
        </button>
      </div>

      {subTab === 'mic' ? (
        <div className="card" style={{ gap: 18 }}>
          <div>
            <span className="field-inline__label">1단계 · 번역할 외국어 선택</span>
            <div className="ex-lang-grid" role="group" aria-label="번역 언어 선택">
              {TARGET_CHIPS.map((lang) => (
                <button
                  key={lang.code}
                  type="button"
                  disabled={running}
                  className={`ex-lang-chip${targetLang === lang.code ? ' is-active' : ''}`}
                  onClick={() => {
                    setTargetLang(lang.code);
                    setTextGlossary(DEFAULT_GLOSSARY_BY_LANG[lang.code] ?? DEFAULT_GLOSSARY_BY_LANG.en!);
                  }}
                >
                  <strong>{lang.label}</strong>
                  <span className="muted" style={{ fontSize: 12 }}>
                    {lang.sub}
                  </span>
                </button>
              ))}
            </div>
          </div>

          <div className="row" style={{ justifyContent: 'space-between' }}>
            <span className="field-inline__label">2단계 · 마이크를 켜고 한국어로 말해 보세요</span>
            {running && (
              <span className={`badge ${wsConnected ? 'badge--ok' : 'badge--accent'}`}>
                {wsConnected ? '실시간 자막 서버 연결됨' : '실시간 자막 서버 연결 중…'}
              </span>
            )}
          </div>

          <div className="live-stage" style={{ minHeight: 200 }}>
            {latest ? (
              <>
                <span className={`badge ${latest.isFinal ? 'badge--ok' : 'badge--accent'}`}>
                  {latest.isFinal ? '문장 확정' : '듣고 있는 중…'}
                </span>
                <p className={`live-stage__orig ${latest.isFinal ? '' : 'is-partial'}`}>
                  {latest.text}
                </p>
                {latest.translated && <p className="live-stage__trans">{latest.translated}</p>}
              </>
            ) : (
              <div style={{ display: 'grid', gap: 12, justifyItems: 'center' }}>
                <p className="muted" style={{ margin: 0, fontSize: 15 }}>
                  {running
                    ? '마이크가 켜졌습니다! 편하게 아무 말이나 한국어로 말해 보세요.'
                    : '아래 버튼을 누르고 한 마디 말해 보세요.'}
                </p>
                <button
                  type="button"
                  className={`btn ex-cta-giant ${running ? 'btn--live' : 'btn--primary'}`}
                  disabled={starting}
                  onClick={() => (running ? stopMic() : void startMic())}
                >
                  {starting ? '마이크 연결 중…' : running ? '⏹ 말하기 끝내기' : '마이크 켜고 말해 보기'}
                </button>
              </div>
            )}
          </div>

          {latest && (
            <div className="row" style={{ justifyContent: 'center' }}>
              <button
                type="button"
                className={`btn ${running ? 'btn--live' : 'btn--primary'}`}
                style={{ minHeight: 48, padding: '0 22px' }}
                onClick={() => (running ? stopMic() : void startMic())}
              >
                {running ? '⏹ 말하기 끝내기' : '다시 마이크 켜기'}
              </button>
              <button type="button" className="btn" onClick={() => setEntries([])}>
                화면 비우기
              </button>
            </div>
          )}

          {micFallbackNotice && (
            <div className="ex-fallback-banner" role="alert">
              <div>
                <strong>마이크 없이도 바로 체험할 수 있어요!</strong>
                <p style={{ margin: '4px 0 0', fontSize: 13 }}>{micFallbackNotice}</p>
              </div>
              <button
                type="button"
                className="btn btn--primary"
                onClick={() => {
                  const fallbackGloss =
                    DEFAULT_GLOSSARY_BY_LANG[targetLang] ?? DEFAULT_GLOSSARY_BY_LANG.en!;
                  setTextGlossary(fallbackGloss);
                  setSubTab('text');
                  void runTextPreset(
                    TEXT_PRESETS[0]!.text,
                    targetLang,
                    fallbackGloss,
                    true,
                  );
                }}
              >
                텍스트 번역 비교 바로 체험하기 →
              </button>
            </div>
          )}

          <div className="sub-section">
            <span className="field-inline__label">
              뭐라고 말할지 막막하다면? 아래 문장을 그대로 읽어 보세요
            </span>
            <div className="ex-prompt-grid">
              {READ_PROMPTS.map((p) => (
                <div key={p} className="ex-prompt-card">
                  “{p}”
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : (
        <div className="card" style={{ gap: 16 }}>
          <div>
            <span className="field-inline__label">
              버튼 한 번만 누르면 팀 고유 용어(TeamFlow · Kanban)를 지키는 AI 번역을 비교할 수 있습니다
            </span>
            <div className="row" style={{ marginTop: 8 }}>
              {TEXT_PRESETS.map((preset) => (
                <button
                  key={preset.title}
                  type="button"
                  className="btn"
                  disabled={trBusy}
                  onClick={() => {
                    setTextInput(preset.text);
                    setTargetLang(preset.targetLang);
                    setTextGlossary(preset.glossary);
                    void runTextPreset(preset.text, preset.targetLang, preset.glossary, true);
                  }}
                >
                  {preset.title}
                </button>
              ))}
            </div>
          </div>

          <div className="ex-lang-grid" role="group" aria-label="번역할 언어">
            {TARGET_CHIPS.map((lang) => (
              <button
                key={lang.code}
                type="button"
                disabled={trBusy}
                className={`ex-lang-chip${targetLang === lang.code ? ' is-active' : ''}`}
                onClick={() => {
                  setTargetLang(lang.code);
                  setTextGlossary(DEFAULT_GLOSSARY_BY_LANG[lang.code] ?? DEFAULT_GLOSSARY_BY_LANG.en!);
                }}
              >
                <strong>{lang.label}</strong>
                <span className="muted" style={{ fontSize: 12 }}>
                  {lang.sub}
                </span>
              </button>
            ))}
          </div>

          <label className="field-stack" htmlFor="ex-tr-input">
            <span className="field-inline__label">
              직접 문장을 바꿔 써 보셔도 됩니다 (Type your own sentence)
            </span>
            <textarea
              id="ex-tr-input"
              className="textarea"
              style={{ minHeight: 88 }}
              value={textInput}
              disabled={trBusy}
              onChange={(e) => setTextInput(e.target.value)}
            />
          </label>

          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              style={{ minHeight: 46, padding: '0 20px' }}
              disabled={trBusy || !textInput.trim()}
              onClick={() => void runTextPreset(textInput, targetLang, textGlossary, true)}
            >
              용어집 AI vs 일반 번역기 비교하기 · Compare
            </button>
            <button
              type="button"
              className="btn"
              style={{ minHeight: 46 }}
              disabled={trBusy || !textInput.trim()}
              onClick={() => void runTextPreset(textInput, targetLang, textGlossary, false)}
            >
              AI 번역만 실행 · Translate
            </button>
          </div>

          <div role="alert" aria-live="assertive" className="alert-slot">
            {trError && <div className="err-box">{trError}</div>}
          </div>

          {trBusy && (
            <InferenceLoadingCard
              label="이 PC 그래픽카드에서 번역하고 있습니다…"
              onCancel={() => abortRef.current?.abort()}
            />
          )}

          {trResult && !trBusy && (
            <div className="ex-answer-box">
              <div className="row" style={{ marginBottom: 8 }}>
                <span className="badge badge--accent">
                  팀 용어 맞춤 AI ({labelEngine(trResult.effective_engine)})
                </span>
                <span
                  className="badge badge--ok mono"
                  title="같은 문장은 방금 계산한 캐시에서 즉시 응답합니다. 새 문장을 입력하면 실시간 GPU 추론(약 1~2초)이 실행됩니다."
                >
                  {fmtLatencyTransparent(trResult.latency_ms, { cached: trResult.cached })}
                </span>
                <span className="badge">팀 고유 용어 적용</span>
              </div>
              <p className="translated-out">
                {highlightTerms(trResult.translated_text, glossaryValues)}
              </p>
            </div>
          )}

          {compareResults && !trBusy && (
            <div className="grid-2">
              {compareResults.map((item, idx) => {
                const isNllb = item.effective_engine.toLowerCase().includes('nllb');
                const hitCount = glossaryValues.filter((gv) =>
                  item.translated_text.toLowerCase().includes(gv.toLowerCase()),
                ).length;
                return (
                  <div
                    key={idx}
                    className={`ex-answer-box ${isNllb ? '' : 'ex-answer-box--glossary'}`}
                  >
                    <div className="row" style={{ marginBottom: 8 }}>
                      <span className={`badge ${isNllb ? '' : 'badge--accent'}`}>
                        {isNllb
                          ? '일반 번역기 · Generic Translator'
                          : '팀 용어 맞춤 AI · Team Glossary AI'}
                      </span>
                      <span
                        className="badge badge--ok mono"
                        title="같은 문장은 캐시에서 즉시 불러옵니다. 문장을 한 글자만 바꿔도 실시간 GPU 번역을 확인할 수 있습니다."
                      >
                        {fmtLatencyTransparent(item.latency_ms, { cached: item.cached })}
                      </span>
                      {!isNllb && hitCount > 0 && (
                        <span className="badge badge--ok">
                          고유 용어 {hitCount}개 유지 · Glossary kept
                        </span>
                      )}
                      {isNllb && hitCount < glossaryValues.length && (
                        <span className="badge badge--warn">
                          고유 명사 직역 주의 · Literal
                        </span>
                      )}
                    </div>
                    <p className="translated-out translated-out--sm">
                      {isNllb
                        ? item.translated_text
                        : highlightTerms(item.translated_text, glossaryValues)}
                    </p>
                    <p className="muted" style={{ margin: '8px 0 0', fontSize: 12 }}>
                      {isNllb
                        ? '일반 번역기는 팀 고유 이름(팀플로우·칸반 등)을 엉뚱한 단어로 직역할 수 있습니다. (Generic MT may mistranslate project names.)'
                        : '초록 강조 표시처럼 팀 고유 용어집을 반영해 브랜드·프로젝트 이름을 정확히 지킵니다. (Preserves exact team glossary terms.)'}
                    </p>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      <div className="ex-next-bar">
        <span>다음 코스에서는 AI가 거짓말을 하지 않고 원문 근거만 답하는지 직접 시험해 볼 수 있어요.</span>
        <button type="button" className="btn btn--primary" onClick={onNextCourse}>
          다음 체험: AI 근거 Q&A (거짓말 테스트) →
        </button>
      </div>
    </div>
  );
}
