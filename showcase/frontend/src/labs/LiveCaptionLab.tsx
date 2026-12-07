import { useEffect, useRef, useState } from 'react';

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

export function LiveCaptionLab() {
  const [running, setRunning] = useState(false);
  const [sourceLang, setSourceLang] = useState('ko');
  const [targetLang, setTargetLang] = useState('en');
  const [asrEngine, setAsrEngine] = useState('faster-whisper');
  const [translationEngine, setTranslationEngine] = useState('qwen');
  const [entries, setEntries] = useState<LiveEntry[]>([]);
  const [error, setError] = useState<string | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const ctxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const rafRef = useRef(0);

  const stop = () => {
    cancelAnimationFrame(rafRef.current);
    if (wsRef.current) {
      try {
        if (wsRef.current.readyState === WebSocket.OPEN) {
          wsRef.current.send(JSON.stringify({ type: 'caption.flush' }));
        }
        wsRef.current.close();
      } catch {
        /* ignore */
      }
      wsRef.current = null;
    }
    if (ctxRef.current) {
      void ctxRef.current.close().catch(() => undefined);
      ctxRef.current = null;
    }
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    setRunning(false);
  };

  useEffect(() => () => stop(), []);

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
    setError(null);
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      });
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
        const msg = JSON.parse(ev.data) as Record<string, unknown>;
        if (msg.type === 'caption.partial' || msg.type === 'caption.final') {
          const item: LiveEntry = {
            segmentId: String(msg.segment_id ?? Date.now()),
            text: String(msg.text ?? ''),
            language: String(msg.language ?? sourceLang),
            translations: (msg.translations as Record<string, string>) ?? {},
            latencyMs: Number(msg.latency_ms ?? 0),
            translationLatencyMs: Number(msg.translation_latency_ms ?? 0),
            isFinal: msg.type === 'caption.final',
          };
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

      ws.onerror = () => setError('실시간 자막 WebSocket 연결 오류');

      const ctx = new AudioContext();
      ctxRef.current = ctx;
      const src = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      src.connect(analyser);

      const proc = ctx.createScriptProcessor(4096, 1, 1);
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
      proc.connect(ctx.destination);

      const drawWave = () => {
        const canvas = canvasRef.current;
        if (canvas) {
          const g = canvas.getContext('2d');
          if (g) {
            const data = new Uint8Array(analyser.frequencyBinCount);
            analyser.getByteTimeDomainData(data);
            g.fillStyle = '#090b10';
            g.fillRect(0, 0, canvas.width, canvas.height);
            g.strokeStyle = '#6366f1';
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
      setRunning(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : '마이크 권한을 허용해 주세요.');
      stop();
    }
  };

  const latest = entries[entries.length - 1] ?? null;

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">실시간 마이크 자막 · 즉시 번역</h1>
          <p className="stage__sub">마이크 PCM16 스트림 → Silero VAD + 스트리밍 자막 + 실시간 다국어 번역</p>
        </div>
        <div className="row">
          <button
            type="button"
            className={`btn ${running ? 'btn--live' : 'btn--primary'}`}
            onClick={() => (running ? stop() : void start())}
          >
            {running ? '● 마이크 중지' : '마이크 실시간 시작'}
          </button>
          <button type="button" className="btn" onClick={() => setEntries([])}>
            기록 비우기
          </button>
        </div>
      </div>

      <div className="card">
        <div className="row">
          <select className="select" value={sourceLang} onChange={(e) => setSourceLang(e.target.value)}>
            <option value="auto">발화: 자동 감지</option>
            <option value="ko">발화: 한국어</option>
            <option value="en">발화: English</option>
            <option value="ja">발화: 日本語</option>
            <option value="zh">발화: 中文</option>
          </select>

          <select className="select" value={targetLang} onChange={(e) => setTargetLang(e.target.value)}>
            <option value="none">번역 끄기 (원문만)</option>
            <option value="en">번역 → English</option>
            <option value="ko">번역 → 한국어</option>
            <option value="ja">번역 → 日本語</option>
            <option value="zh">번역 → 中文</option>
            <option value="es">번역 → Español</option>
          </select>

          <select className="select" value={asrEngine} onChange={(e) => setAsrEngine(e.target.value)}>
            <option value="faster-whisper">ASR: faster-whisper turbo</option>
            <option value="qwen3">ASR: Qwen3-ASR-1.7B</option>
          </select>

          <select
            className="select"
            value={translationEngine}
            onChange={(e) => setTranslationEngine(e.target.value)}
          >
            <option value="qwen">번역: Qwen2.5-3B (캐시)</option>
            <option value="translategemma">번역: TranslateGemma-4B</option>
            <option value="nllb">번역: NLLB-200 (초고속)</option>
          </select>
        </div>

        <canvas ref={canvasRef} width={760} height={54} className="wave-canvas" />
        {error && <div className="err-box">{error}</div>}
      </div>

      <div className="live-stage" aria-live="polite">
        {latest ? (
          <>
            <p className={`live-stage__orig${latest.isFinal ? '' : ' is-partial'}`}>
              {latest.text}
            </p>
            {targetLang !== 'none' && latest.translations[targetLang] && (
              <p className="live-stage__trans">{latest.translations[targetLang]}</p>
            )}
            <div className="row">
              <span className="badge mono">ASR {latest.latencyMs}ms</span>
              {latest.translationLatencyMs > 0 && (
                <span className="badge badge--accent mono">번역 {latest.translationLatencyMs}ms</span>
              )}
              <span className={`badge ${latest.isFinal ? 'badge--ok' : ''}`}>
                {latest.isFinal ? '확정' : '인식 중'}
              </span>
            </div>
          </>
        ) : (
          <span className="muted">
            {running ? '지금 마이크에 말씀하시면 실시간 자막이 표시됩니다…' : '상단 버튼으로 마이크를 켜고 말해 보세요'}
          </span>
        )}
      </div>

      {entries.length > 0 && (
        <div className="card">
          <div className="seg-list">
            {entries
              .slice()
              .reverse()
              .map((item) => (
                <div key={item.segmentId} className="seg-row">
                  <div className="seg-row__head">
                    <span className={`badge ${item.isFinal ? 'badge--ok' : ''}`}>
                      {item.isFinal ? '확정' : '실시간'}
                    </span>
                    <span className="mono muted">{item.latencyMs}ms</span>
                  </div>
                  <p className="seg-row__text">{item.text}</p>
                  {targetLang !== 'none' && item.translations[targetLang] && (
                    <p style={{ margin: 0, color: 'var(--sky)', fontSize: 13 }}>
                      {item.translations[targetLang]}
                    </p>
                  )}
                </div>
              ))}
          </div>
        </div>
      )}
    </>
  );
}
