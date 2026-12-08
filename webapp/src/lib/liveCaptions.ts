/**
 * 실시간 자막 · 실시간 번역 브라우저 클라이언트
 *
 * - 마이크에서 16kHz Mono PCM16(250ms 프레임)을 받아
 *   `WS /api/meetings/{meetingId}/captions` 로 전송한다.
 * - 참여자별로 원하는 번역 언어(`none` | `en` | `ko` | `ja` | `zh` | `es` | `fr` | `de` | `vi`)를
 *   독립적으로 선택하며, 방에서 실제 구독된 언어만 온디맨드 번역한다.
 * - 통화 음소거(`setMuted(true)`) 시 즉시 PCM 전송을 차단하고 마이크 트랙을 비활성화한다 (`CAP-001`).
 * - 비정상 단절 시 1s→2s→4s 지수 백오프 자동 재연결 + 수동 `reconnectNow()` 를 제공한다 (`CAP-005`).
 */

export interface CaptionEntry {
  segmentId: string;
  speakerId: number;
  speakerName: string;
  text: string;
  sourceLang: string;
  translations: Record<string, string>;
  startMs: number;
  endMs: number;
  latencyMs: number;
  translationLatencyMs: number;
  isFinal: boolean;
  receivedAt: number;
  /** 마지막 partial/final 갱신 시각 (다중 화자 starvation 방지, CAP-003). */
  updatedAt: number;
}

export interface CaptionLanguageOption {
  code: string;
  label: string;
}

export const CAPTION_TARGET_LANGUAGES: readonly CaptionLanguageOption[] = [
  { code: 'none', label: '원문만 (번역 끄기)' },
  { code: 'en', label: 'English (영어)' },
  { code: 'ko', label: '한국어' },
  { code: 'ja', label: '日本語 (일본어)' },
  { code: 'zh', label: '中文 (중국어)' },
  { code: 'es', label: 'Español (스페인어)' },
  { code: 'fr', label: 'Français (프랑스어)' },
  { code: 'de', label: 'Deutsch (독일어)' },
  { code: 'vi', label: 'Tiếng Việt (베트남어)' },
];

export const CAPTION_SOURCE_LANGUAGES: readonly CaptionLanguageOption[] = [
  { code: 'auto', label: '자동 감지' },
  { code: 'ko', label: '한국어' },
  { code: 'en', label: 'English (영어)' },
  { code: 'ja', label: '日本語 (일본어)' },
  { code: 'zh', label: '中文 (중국어)' },
];

export function downsampleToPcm16(
  input: Float32Array,
  inputRate: number,
  targetRate = 16000,
): Int16Array {
  if (inputRate === targetRate) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i += 1) {
      const s = Math.max(-1, Math.min(1, input[i] ?? 0));
      out[i] = s < 0 ? Math.round(s * 32768) : Math.round(s * 32767);
    }
    return out;
  }
  const ratio = inputRate / targetRate;
  const newLength = Math.max(1, Math.round(input.length / ratio));
  const out = new Int16Array(newLength);
  for (let i = 0; i < newLength; i += 1) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let count = 0;
    for (let j = start; j < end; j += 1) {
      sum += input[j] ?? 0;
      count += 1;
    }
    const sample = count > 0 ? sum / count : (input[start] ?? 0);
    const clamped = Math.max(-1, Math.min(1, sample));
    out[i] = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
  }
  return out;
}

function formatSrtTime(ms: number): string {
  const safe = Math.max(0, Math.floor(ms));
  const h = Math.floor(safe / 3600000);
  const m = Math.floor((safe % 3600000) / 60000);
  const s = Math.floor((safe % 60000) / 1000);
  const rem = safe % 1000;
  const pad = (n: number, w = 2) => String(n).padStart(w, '0');
  return `${pad(h)}:${pad(m)}:${pad(s)},${pad(rem, 3)}`;
}

export function formatCaptionClock(ms: number): string {
  const safe = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export function buildCaptionsSrt(
  entries: readonly CaptionEntry[],
  targetLang: string,
): string {
  const finals = entries
    .filter((e) => e.isFinal && e.text.trim().length > 0)
    .slice()
    .sort((a, b) => a.startMs - b.startMs || a.receivedAt - b.receivedAt);
  let lastEnd = 0;
  return finals
    .map((entry, idx) => {
      const start = Math.max(lastEnd, entry.startMs);
      const end = Math.max(start + 500, entry.endMs);
      lastEnd = end;
      const translated =
        targetLang !== 'none' ? (entry.translations[targetLang] ?? '').trim() : '';
      const lines = [`[${entry.speakerName}] ${entry.text}`];
      if (translated) lines.push(translated);
      return `${idx + 1}\n${formatSrtTime(start)} --> ${formatSrtTime(end)}\n${lines.join('\n')}`;
    })
    .join('\n\n');
}

export type LiveCaptionStatus = 'connecting' | 'reconnecting' | 'connected' | 'closed' | 'error';

export interface LiveCaptionSessionOptions {
  wsUrl: string;
  sourceLang: string;
  targetLang: string;
  captureMic: boolean;
  inputDeviceId?: string;
  muted?: boolean;
  onCaption: (entry: CaptionEntry) => void;
  onStatusChange?: (status: LiveCaptionStatus, detail?: string) => void;
  onSlowConnection?: (slow: boolean) => void;
}

const MAX_RECONNECT_ATTEMPTS = 4;
const MAX_WS_BUFFERED_BYTES = 256 * 1024;
const POLICY_CLOSE_CODES = new Set([1008, 4401, 4403, 4404]);

export class LiveCaptionClient {
  private ws: WebSocket | null = null;
  private audioCtx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private processor: ScriptProcessorNode | null = null;
  private gainNode: GainNode | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private pcmQueue: Int16Array[] = [];
  private pcmSamples = 0;
  private closed = false;
  private muted = false;
  private reconnectAttempts = 0;
  private reconnectTimer: number | null = null;
  private slowNotified = false;
  private opts: LiveCaptionSessionOptions;

  constructor(opts: LiveCaptionSessionOptions) {
    this.opts = { ...opts };
    this.muted = Boolean(opts.muted);
  }

  async start(): Promise<void> {
    this.closed = false;
    this.reconnectAttempts = 0;
    this.clearReconnectTimer();
    this.openSocket('connecting');
  }

  reconnectNow(): void {
    if (this.closed) {
      this.closed = false;
    }
    this.reconnectAttempts = 0;
    this.clearReconnectTimer();
    this.teardownSocketOnly();
    this.openSocket('connecting');
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private teardownSocketOnly(): void {
    this.stopMicCapture();
    if (this.ws) {
      const old = this.ws;
      this.ws = null;
      old.onopen = null;
      old.onmessage = null;
      old.onerror = null;
      old.onclose = null;
      try {
        old.close();
      } catch {
        /* ignore */
      }
    }
  }

  private openSocket(initialStatus: 'connecting' | 'reconnecting', detail?: string): void {
    if (this.closed) return;
    this.opts.onStatusChange?.(initialStatus, detail);
    const url = new URL(this.opts.wsUrl, window.location.origin);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    url.searchParams.set('source_lang', this.opts.sourceLang);
    url.searchParams.set('target_lang', this.opts.targetLang);

    const ws = new WebSocket(url.toString());
    ws.binaryType = 'arraybuffer';
    this.ws = ws;

    ws.onopen = () => {
      if (this.closed || this.ws !== ws) {
        ws.close();
        return;
      }
      this.reconnectAttempts = 0;
      this.slowNotified = false;
      this.opts.onSlowConnection?.(false);
      // CONNECTING 중 변경된 언어 설정을 즉시 동기화한다 (CAP-009).
      try {
        ws.send(
          JSON.stringify({
            type: 'caption.config',
            source_lang: this.opts.sourceLang,
            target_lang: this.opts.targetLang,
          }),
        );
      } catch {
        /* ignore */
      }
      this.opts.onStatusChange?.('connected');
      if (this.opts.captureMic) {
        void this.startMicCapture().catch((err: unknown) => {
          if (this.closed) return;
          const msg = err instanceof Error ? err.message : '마이크 소리를 불러오지 못했습니다';
          this.opts.onStatusChange?.('error', msg);
        });
      }
    };

    ws.onmessage = (event) => {
      if (typeof event.data !== 'string') return;
      try {
        const msg = JSON.parse(event.data) as Record<string, unknown>;
        if (msg.type === 'caption.error') {
          const detailMsg = String(msg.message ?? '실시간 자막 처리 중 오류가 발생했습니다');
          this.opts.onStatusChange?.('error', detailMsg);
          return;
        }
        if (msg.type === 'caption.partial' || msg.type === 'caption.final') {
          const now = Date.now();
          this.opts.onCaption({
            segmentId: String(msg.segment_id ?? `${now}`),
            speakerId: Number(msg.speaker_id ?? 0),
            speakerName: String(msg.speaker_name ?? '참여자'),
            text: String(msg.text ?? ''),
            sourceLang: String(msg.source_lang ?? msg.language ?? 'ko'),
            translations:
              msg.translations && typeof msg.translations === 'object'
                ? (msg.translations as Record<string, string>)
                : {},
            startMs: Number(msg.start_ms ?? 0),
            endMs: Number(msg.end_ms ?? 0),
            latencyMs: Number(msg.latency_ms ?? 0),
            translationLatencyMs: Number(msg.translation_latency_ms ?? 0),
            isFinal: msg.type === 'caption.final',
            receivedAt: now,
            updatedAt: now,
          });
        }
      } catch {
        /* ignore malformed ws frame */
      }
    };

    ws.onerror = () => {
      if (!this.closed && this.ws === ws) {
        this.opts.onStatusChange?.('error', '자막 연결에 실패했습니다');
      }
    };

    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.stopMicCapture();
      if (this.closed) return;

      const reasonText = (ev.reason || '').trim();
      if (POLICY_CLOSE_CODES.has(ev.code)) {
        this.opts.onStatusChange?.(
          'error',
          reasonText || '녹음 동의 또는 회의 상태 변경으로 자막이 종료되었습니다',
        );
        return;
      }

      if (ev.code === 1000) {
        this.opts.onStatusChange?.('closed', reasonText || undefined);
        return;
      }

      // 비정상 단절 시 1s -> 2s -> 4s 지수 백오프 자동 재연결 (CAP-005)
      if (this.reconnectAttempts < MAX_RECONNECT_ATTEMPTS) {
        const delayMs = Math.min(4000, 1000 * 2 ** this.reconnectAttempts);
        this.reconnectAttempts += 1;
        this.opts.onStatusChange?.(
          'reconnecting',
          `자막 연결이 끊겼습니다. ${Math.round(delayMs / 1000)}초 후 다시 연결합니다 (${this.reconnectAttempts}/${MAX_RECONNECT_ATTEMPTS})`,
        );
        this.reconnectTimer = window.setTimeout(() => {
          this.reconnectTimer = null;
          this.openSocket('reconnecting');
        }, delayMs);
      } else {
        this.opts.onStatusChange?.(
          'error',
          reasonText || '자막 연결이 끊겼습니다. 다시 연결 버튼을 눌러 주세요.',
        );
      }
    };
  }

  setMuted(muted: boolean): void {
    const next = Boolean(muted);
    if (this.muted === next) return;
    this.muted = next;
    if (this.stream) {
      for (const track of this.stream.getAudioTracks()) {
        track.enabled = !next;
      }
    }
    if (next) {
      this.pcmQueue = [];
      this.pcmSamples = 0;
      this.flush();
    }
  }

  updateConfig(config: { sourceLang?: string; targetLang?: string }): void {
    if (config.sourceLang !== undefined) this.opts.sourceLang = config.sourceLang;
    if (config.targetLang !== undefined) this.opts.targetLang = config.targetLang;
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(
        JSON.stringify({
          type: 'caption.config',
          source_lang: this.opts.sourceLang,
          target_lang: this.opts.targetLang,
        }),
      );
    }
  }

  flush(): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ type: 'caption.flush' }));
    }
  }

  private async startMicCapture(): Promise<void> {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('이 브라우저는 실시간 마이크를 지원하지 않습니다');
    }
    const baseAudio: MediaTrackConstraints = {
      channelCount: 1,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    };
    const devId = (this.opts.inputDeviceId ?? '').trim();
    let stream: MediaStream;
    if (devId && devId !== 'default') {
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { ...baseAudio, deviceId: { exact: devId } },
        });
      } catch {
        stream = await navigator.mediaDevices.getUserMedia({ audio: baseAudio });
      }
    } else {
      stream = await navigator.mediaDevices.getUserMedia({ audio: baseAudio });
    }

    if (this.closed || !this.ws || this.ws.readyState !== WebSocket.OPEN) {
      stream.getTracks().forEach((t) => t.stop());
      return;
    }

    // 현재 음소거 상태면 트랙을 즉시 비활성화한다 (CAP-001).
    for (const track of stream.getAudioTracks()) {
      track.enabled = !this.muted;
    }
    this.stream = stream;

    const ctx = new AudioContext();
    this.audioCtx = ctx;
    if (ctx.state === 'suspended') {
      await ctx.resume().catch(() => undefined);
    }
    if (this.closed) {
      this.stopMicCapture();
      return;
    }

    const source = ctx.createMediaStreamSource(stream);
    this.sourceNode = source;
    const proc = ctx.createScriptProcessor(4096, 1, 1);
    this.processor = proc;
    // 무음 Gain(0) 경유로 연결해 마이크 에코/스피커 피드백을 원천 차단한다 (CAP-009).
    const zeroGain = ctx.createGain();
    zeroGain.gain.value = 0;
    this.gainNode = zeroGain;

    const FRAME_SAMPLES = 4000;
    proc.onaudioprocess = (ev) => {
      if (this.closed || this.muted || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      if (this.ws.bufferedAmount > MAX_WS_BUFFERED_BYTES) {
        if (!this.slowNotified) {
          this.slowNotified = true;
          this.opts.onSlowConnection?.(true);
        }
        return;
      }
      if (this.slowNotified && this.ws.bufferedAmount < MAX_WS_BUFFERED_BYTES / 4) {
        this.slowNotified = false;
        this.opts.onSlowConnection?.(false);
      }
      const input = ev.inputBuffer.getChannelData(0);
      const pcm = downsampleToPcm16(input, ctx.sampleRate, 16000);
      this.pcmQueue.push(pcm);
      this.pcmSamples += pcm.length;
      if (this.pcmSamples >= FRAME_SAMPLES) {
        const merged = new Int16Array(this.pcmSamples);
        let offset = 0;
        for (const chunk of this.pcmQueue) {
          merged.set(chunk, offset);
          offset += chunk.length;
        }
        this.pcmQueue = [];
        this.pcmSamples = 0;
        this.ws.send(merged.buffer);
      }
    };

    source.connect(proc);
    proc.connect(zeroGain);
    zeroGain.connect(ctx.destination);
  }

  private stopMicCapture(): void {
    try {
      this.processor?.disconnect();
      this.gainNode?.disconnect();
      this.sourceNode?.disconnect();
    } catch {
      /* ignore */
    }
    this.processor = null;
    this.gainNode = null;
    this.sourceNode = null;
    if (this.audioCtx) {
      void this.audioCtx.close().catch(() => undefined);
      this.audioCtx = null;
    }
    if (this.stream) {
      this.stream.getTracks().forEach((t) => t.stop());
      this.stream = null;
    }
    this.pcmQueue = [];
    this.pcmSamples = 0;
  }

  stop(): void {
    this.closed = true;
    this.clearReconnectTimer();
    this.stopMicCapture();
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      ws.onclose = null;
      ws.onerror = null;
      try {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'caption.flush' }));
          window.setTimeout(() => {
            try {
              ws.close(1000, 'user_stopped');
            } catch {
              /* ignore */
            }
          }, 180);
        } else {
          ws.close();
        }
      } catch {
        /* ignore */
      }
    }
    this.opts.onStatusChange?.('closed');
  }
}
