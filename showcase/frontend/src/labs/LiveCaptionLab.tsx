import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { fmtLatency, LANGUAGE_OPTIONS } from '../labels.ts';

interface LiveEntry {
  segmentId: string;
  text: string;
  language: string;
  translations: Record<string, string>;
  latencyMs: number;
  translationLatencyMs: number;
  isFinal: boolean;
}

function downsample16k(input: Float32Array, sampleRate: number): Int16Array {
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

function friendlyMicError(err: unknown): string {
  const name = err instanceof Error ? err.name : '';
  const msg = err instanceof Error ? err.message : String(err ?? '');
  const lower = `${name} ${msg}`.toLowerCase();
  if (lower.includes('notfounderror') || lower.includes('device not found') || lower.includes('devicesnotfound')) {
    return '연결된 마이크를 찾지 못했습니다. PC에 마이크가 연결되어 있는지 확인해 주세요.';
  }
  if (lower.includes('notallowederror') || lower.includes('permission denied') || lower.includes('permission')) {
    return '마이크 권한이 거부되었습니다. 브라우저 주소창 옆 권한 아이콘에서 마이크를 허용해 주세요.';
  }
  if (lower.includes('notreadableerror') || lower.includes('trackstarterror') || lower.includes('in use')) {
    return '다른 앱이 마이크를 사용 중입니다. 사용 중인 앱을 닫고 다시 시도해 주세요.';
  }
  if (lower.includes('securityerror')) {
    return '보안 연결(HTTPS 또는 localhost) 환경에서만 마이크를 사용할 수 있습니다.';
  }
  return msg || '마이크를 시작하지 못했습니다. 장치 연결과 권한을 확인해 주세요.';
}

export function LiveCaptionLab({ onRunComplete }: { onRunComplete?: () => void }) {
  const [running, setRunning] = useState(false);
  const [starting, setStarting] = useState(false);
  const [sourceLang, setSourceLang] = useState('ko');
  const [targetLang, setTargetLang] = useState('en');
  const [asrEngine, setAsrEngine] = useState('faster-whisper');
  const [translationEngine, setTranslationEngine] = useState('qwen');
  const [entries, setEntries] = useState<LiveEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [finalAnnouncement, setFinalAnnouncement] = useState('');

  const wsRef = useRef<WebSocket | null>(null);
  const ctxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const rafRef = useRef(0);
  const startingRef = useRef(false);
  const intentionalCloseRef = useRef(false);
  const closeTimerRef = useRef<number | null>(null);
  const waveBufRef = useRef<Uint8Array<ArrayBuffer> | null>(null);
  const hadFinalRef = useRef(false);
  const onRunCompleteRef = useRef(onRunComplete);
  onRunCompleteRef.current = onRunComplete;

  const drawIdleWave = useCallback(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const g = canvas.getContext('2d');
    if (!g) return;
    const styles = getComputedStyle(document.documentElement);
    const bg = styles.getPropertyValue('--bg').trim() || '#090b10';
    const line = styles.getPropertyValue('--line-strong').trim() || '#323d58';
    g.fillStyle = bg;
    g.fillRect(0, 0, canvas.width, canvas.height);
    g.strokeStyle = line;
    g.lineWidth = 1.5;
    g.setLineDash([4, 6]);
    g.beginPath();
    g.moveTo(0, canvas.height / 2);
    g.lineTo(canvas.width, canvas.height / 2);
    g.stroke();
    g.setLineDash([]);
  }, []);

  const teardownMedia = useCallback(() => {
    cancelAnimationFrame(rafRef.current);
    if (ctxRef.current) {
      void ctxRef.current.close().catch(() => undefined);
      ctxRef.current = null;
    }
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    drawIdleWave();
  }, [drawIdleWave]);

  const stop = useCallback(
    (withFlush = true) => {
      if (closeTimerRef.current !== null) {
        window.clearTimeout(closeTimerRef.current);
        closeTimerRef.current = null;
      }
      intentionalCloseRef.current = true;
      startingRef.current = false;
      setStarting(false);
      teardownMedia();

      const ws = wsRef.current;
      wsRef.current = null;
      if (ws) {
        try {
          if (withFlush && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'caption.flush' }));
            // CAP-008: 마지막 발화 flush 응답을 받을 수 있도록 짧은 유예 후 소켓 종료
            closeTimerRef.current = window.setTimeout(() => {
              closeTimerRef.current = null;
              try {
                ws.close(1000, 'user_stop');
              } catch {
                /* ignore */
              }
              if (hadFinalRef.current) {
                onRunCompleteRef.current?.();
                hadFinalRef.current = false;
              }
            }, 350);
          } else {
            ws.close(1000, 'user_stop');
            if (hadFinalRef.current) {
              onRunCompleteRef.current?.();
              hadFinalRef.current = false;
            }
          }
        } catch {
          /* ignore */
        }
      }
      setRunning(false);
    },
    [teardownMedia],
  );

  useEffect(() => {
    drawIdleWave();
    const obs = new MutationObserver(() => {
      if (!ctxRef.current) drawIdleWave();
    });
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    return () => {
      obs.disconnect();
      stop(false);
    };
  }, [drawIdleWave, stop]);

  useEffect(() => {
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: 'caption.config',
          source_lang: sourceLang,
          target_lang: targetLang,
          asr_engine: asrEngine,
          translation_engine: translationEngine,
        }),
      );
    }
  }, [sourceLang, targetLang, asrEngine, translationEngine]);

  const start = async () => {
    // CAP-008: 중복 시작 잠금
    if (startingRef.current || running) return;
    startingRef.current = true;
    intentionalCloseRef.current = false;
    hadFinalRef.current = false;
    setStarting(true);
    setError(null);
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error('이 브라우저에서는 마이크 입력을 지원하지 않습니다.');
      }
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      });
      if (!startingRef.current) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      streamRef.current = stream;

      const wsUrl = new URL('/api/showcase/ws/live-caption', window.location.origin);
      wsUrl.protocol = wsUrl.protocol === 'https:' ? 'wss:' : 'ws:';
      wsUrl.searchParams.set('source_lang', sourceLang);
      wsUrl.searchParams.set('target_lang', targetLang);
      wsUrl.searchParams.set('asr_engine', asrEngine);
      wsUrl.searchParams.set('translation_engine', translationEngine);

      const ws = new WebSocket(wsUrl.toString());
      ws.binaryType = 'arraybuffer';
      wsRef.current = ws;

      ws.onmessage = (ev) => {
        if (typeof ev.data !== 'string') return;
        let msg: Record<string, unknown>;
        try {
          msg = JSON.parse(ev.data) as Record<string, unknown>;
        } catch {
          return;
        }
        if (msg.type === 'caption.error') {
          setError(String(msg.message ?? '실시간 자막 처리 중 오류가 발생했습니다.'));
          return;
        }
        if (msg.type === 'caption.partial' || msg.type === 'caption.final') {
          const isFinal = msg.type === 'caption.final';
          const text = String(msg.text ?? '');
          const translations = (msg.translations as Record<string, string>) ?? {};
          const item: LiveEntry = {
            segmentId: String(msg.segment_id ?? Date.now()),
            text,
            language: String(msg.language ?? sourceLang),
            translations,
            latencyMs: Number(msg.latency_ms ?? 0),
            translationLatencyMs: Number(msg.translation_latency_ms ?? 0),
            isFinal,
          };
          if (isFinal && text.trim()) {
            hadFinalRef.current = true;
            const tr = targetLang !== 'none' ? translations[targetLang] : '';
            setFinalAnnouncement(tr ? `${text} (${tr})` : text);
          }
          setEntries((prev) => {
            const idx = prev.findIndex((x) => x.segmentId === item.segmentId);
            if (idx !== -1) {
              const next = prev.slice();
              next[idx] = item;
              return next;
            }
            return [...prev.slice(-99), item];
          });
        }
      };

      ws.onerror = () => {
        if (!intentionalCloseRef.current) {
          setError('실시간 자막 서버와 연결하지 못했습니다. AI 허브(:8830) 상태를 확인해 주세요.');
        }
      };

      ws.onclose = () => {
        if (wsRef.current === ws) {
          wsRef.current = null;
        }
        if (!intentionalCloseRef.current) {
          teardownMedia();
          setRunning(false);
          setStarting(false);
          startingRef.current = false;
          setError((prev) => prev ?? '실시간 자막 연결이 종료되었습니다. 다시 시작해 주세요.');
        }
      };

      const ctx = new AudioContext();
      ctxRef.current = ctx;
      await ctx.resume();
      const src = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      src.connect(analyser);

      // PERF-007: 파형 버퍼 1회만 할당해 60fps GC 압력 제거
      waveBufRef.current = new Uint8Array(new ArrayBuffer(analyser.frequencyBinCount));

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

      const drawWave = () => {
        const canvas = canvasRef.current;
        const data = waveBufRef.current;
        if (canvas && data) {
          const g = canvas.getContext('2d');
          if (g) {
            analyser.getByteTimeDomainData(data);
            const styles = getComputedStyle(document.documentElement);
            g.fillStyle = styles.getPropertyValue('--bg').trim() || '#090b10';
            g.fillRect(0, 0, canvas.width, canvas.height);
            g.strokeStyle = styles.getPropertyValue('--accent').trim() || '#4f46e5';
            g.lineWidth = 2;
            g.beginPath();
            const step = canvas.width / data.length;
            for (let i = 0; i < data.length; i += 1) {
              const y = ((data[i]! - 128) / 128) * (canvas.height * 0.42) + canvas.height / 2;
              if (i === 0) g.moveTo(0, y);
              else g.lineTo(i * step, y);
            }
            g.stroke();
          }
        }
        rafRef.current = requestAnimationFrame(drawWave);
      };
      drawWave();
      startingRef.current = false;
      setStarting(false);
      setRunning(true);
    } catch (e) {
      setError(friendlyMicError(e));
      stop(false);
    }
  };

  const latest = entries[entries.length - 1] ?? null;
  const reversedEntries = useMemo(() => entries.slice().reverse(), [entries]);

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">실시간 마이크 자막 · 즉시 번역</h1>
          <p className="stage__sub">마이크로 말하면 실시간으로 텍스트 자막과 다국어 번역이 바로 표시됩니다</p>
        </div>
        <div className="row">
          <button
            type="button"
            className={`btn ${running ? 'btn--live' : 'btn--primary'}`}
            disabled={starting}
            onClick={() => (running ? stop(true) : void start())}
          >
            {starting ? '마이크 연결 중…' : running ? '● 마이크 중지' : '마이크 실시간 시작'}
          </button>
          <button
            type="button"
            className="btn"
            disabled={entries.length === 0}
            onClick={() => setEntries([])}
          >
            기록 비우기
          </button>
        </div>
      </div>

      <div className="card">
        <div className="control-grid">
          <label className="field-inline" htmlFor="lc-src-lang">
            <span className="field-inline__label">발언 언어</span>
            <select
              id="lc-src-lang"
              className="select"
              value={sourceLang}
              onChange={(e) => setSourceLang(e.target.value)}
            >
              <option value="auto">자동 감지</option>
              {LANGUAGE_OPTIONS.map((l) => (
                <option key={l.code} value={l.code}>
                  {l.label}
                </option>
              ))}
            </select>
          </label>

          <label className="field-inline" htmlFor="lc-tgt-lang">
            <span className="field-inline__label">번역 언어</span>
            <select
              id="lc-tgt-lang"
              className="select"
              value={targetLang}
              onChange={(e) => setTargetLang(e.target.value)}
            >
              <option value="none">번역 끄기 (원문만)</option>
              {LANGUAGE_OPTIONS.map((l) => (
                <option key={l.code} value={l.code}>
                  {l.label}
                </option>
              ))}
            </select>
          </label>

          <label className="field-inline" htmlFor="lc-asr-engine">
            <span className="field-inline__label">음성 인식 엔진</span>
            <select
              id="lc-asr-engine"
              className="select"
              value={asrEngine}
              onChange={(e) => setAsrEngine(e.target.value)}
            >
              <option value="faster-whisper">faster-whisper (초고속)</option>
              <option value="qwen3">Qwen3-ASR-1.7B (한국어 정밀)</option>
            </select>
          </label>

          <label className="field-inline" htmlFor="lc-tr-engine">
            <span className="field-inline__label">번역 엔진</span>
            <select
              id="lc-tr-engine"
              className="select"
              value={translationEngine}
              onChange={(e) => setTranslationEngine(e.target.value)}
            >
              <option value="qwen">Qwen2.5-3B (권장)</option>
              <option value="translategemma">TranslateGemma-4B</option>
              <option value="nllb">NLLB-200 (초고속)</option>
            </select>
          </label>
        </div>

        <div className="wave-wrap">
          <canvas
            ref={canvasRef}
            width={760}
            height={54}
            className="wave-canvas"
            aria-label={running ? '실시간 마이크 입력 파형' : '마이크 대기 상태'}
          />
          {!running && <span className="wave-wrap__hint">마이크 대기 중</span>}
        </div>
        <div role="alert" aria-live="assertive" className="alert-slot">
          {error && <div className="err-box">{error}</div>}
        </div>
      </div>

      {/* A11Y-003: 스크린리더용 확정 문장 전용 라이브 영역 */}
      <div className="sr-only" aria-live="polite" aria-atomic="true">
        {finalAnnouncement}
      </div>

      <div className="live-stage">
        {latest ? (
          <>
            <p className={`live-stage__orig${latest.isFinal ? '' : ' is-partial'}`}>
              {latest.text}
            </p>
            {targetLang !== 'none' && latest.translations[targetLang] && (
              <p className="live-stage__trans">{latest.translations[targetLang]}</p>
            )}
            <div className="row">
              <span className="badge mono">음성 인식 {fmtLatency(latest.latencyMs)}</span>
              {latest.translationLatencyMs > 0 && (
                <span className="badge badge--accent mono">
                  번역 {fmtLatency(latest.translationLatencyMs)}
                </span>
              )}
              <span className={`badge ${latest.isFinal ? 'badge--ok' : ''}`}>
                {latest.isFinal ? '확정' : '인식 중'}
              </span>
            </div>
          </>
        ) : (
          <span className="muted">
            {running
              ? '지금 마이크에 말씀하시면 실시간 자막이 표시됩니다…'
              : '상단 버튼으로 마이크를 켜고 말해 보세요'}
          </span>
        )}
      </div>

      {reversedEntries.length > 0 && (
        <div className="card">
          <div className="seg-list">
            {reversedEntries.map((item) => (
              <div key={item.segmentId} className="seg-row">
                <div className="seg-row__head">
                  <span className={`badge ${item.isFinal ? 'badge--ok' : ''}`}>
                    {item.isFinal ? '확정' : '인식 중'}
                  </span>
                  <span className="mono muted">{fmtLatency(item.latencyMs)}</span>
                </div>
                <p className="seg-row__text">{item.text}</p>
                {targetLang !== 'none' && item.translations[targetLang] && (
                  <p className="live-trans-line">{item.translations[targetLang]}</p>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </>
  );
}
