/**
 * Zoom 스타일 실시간 자막 · 실시간 번역 브라우저 클라이언트
 *
 * - 마이크에서 16kHz Mono PCM16(250ms 프레임)을 캡처해
 *   `WS /api/meetings/{meetingId}/captions` 로 전송한다.
 * - 참여자별로 원하는 번역 언어(`none` | `en` | `ko` | `ja` | `zh` | `es` | `fr` | `de` | `vi`)를
 *   독립적으로 선택하며, 서버는 방에서 실제 구독된 언어만 온디맨드 번역한다.
 * - 음성과 자막은 기본적으로 메모리 스트림 전용(휘발성)이며, 원할 때만 로컬 SRT 로 내보낼 수 있다.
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
  { code: 'en', label: 'English' },
  { code: 'ja', label: '日本語' },
  { code: 'zh', label: '中文' },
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

export function buildCaptionsSrt(
  entries: readonly CaptionEntry[],
  targetLang: string,
): string {
  const finals = entries.filter((e) => e.isFinal && e.text.trim().length > 0);
  return finals
    .map((entry, idx) => {
      const translated =
        targetLang !== 'none' ? (entry.translations[targetLang] ?? '').trim() : '';
      const lines = [`[${entry.speakerName}] ${entry.text}`];
      if (translated) lines.push(translated);
      return `${idx + 1}\n${formatSrtTime(entry.startMs)} --> ${formatSrtTime(
        Math.max(entry.startMs + 500, entry.endMs),
      )}\n${lines.join('\n')}`;
    })
    .join('\n\n');
}

export interface LiveCaptionSessionOptions {
  wsUrl: string;
  sourceLang: string;
  targetLang: string;
  captureMic: boolean;
  onCaption: (entry: CaptionEntry) => void;
  onStatusChange?: (status: 'connecting' | 'connected' | 'closed' | 'error', detail?: string) => void;
}

export class LiveCaptionClient {
  private ws: WebSocket | null = null;
  private audioCtx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private processor: ScriptProcessorNode | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private pcmQueue: Int16Array[] = [];
  private pcmSamples = 0;
  private closed = false;
  private opts: LiveCaptionSessionOptions;

  constructor(opts: LiveCaptionSessionOptions) {
    this.opts = opts;
  }

  async start(): Promise<void> {
    this.closed = false;
    this.opts.onStatusChange?.('connecting');
    const url = new URL(this.opts.wsUrl, window.location.origin);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    url.searchParams.set('source_lang', this.opts.sourceLang);
    url.searchParams.set('target_lang', this.opts.targetLang);

    const ws = new WebSocket(url.toString());
    ws.binaryType = 'arraybuffer';
    this.ws = ws;

    ws.onopen = () => {
      if (this.closed) {
        ws.close();
        return;
      }
      this.opts.onStatusChange?.('connected');
      if (this.opts.captureMic) {
        void this.startMicCapture().catch((err: unknown) => {
          const msg = err instanceof Error ? err.message : '마이크 자막 캡처를 시작하지 못했습니다';
          this.opts.onStatusChange?.('error', msg);
        });
      }
    };

    ws.onmessage = (event) => {
      if (typeof event.data !== 'string') return;
      try {
        const msg = JSON.parse(event.data) as Record<string, unknown>;
        if (msg.type === 'caption.partial' || msg.type === 'caption.final') {
          this.opts.onCaption({
            segmentId: String(msg.segment_id ?? `${Date.now()}`),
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
            receivedAt: Date.now(),
          });
        }
      } catch {
        /* ignore malformed ws frame */
      }
    };

    ws.onerror = () => {
      if (!this.closed) {
        this.opts.onStatusChange?.('error', '실시간 자막 서버 연결에 실패했습니다');
      }
    };

    ws.onclose = () => {
      this.stopMicCapture();
      if (!this.closed) {
        this.opts.onStatusChange?.('closed');
      }
    };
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
      throw new Error('이 브라우저는 마이크 스트리밍을 지원하지 않습니다');
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    if (this.closed) {
      stream.getTracks().forEach((t) => t.stop());
      return;
    }
    this.stream = stream;
    const ctx = new AudioContext();
    this.audioCtx = ctx;
    const source = ctx.createMediaStreamSource(stream);
    this.sourceNode = source;
    const proc = ctx.createScriptProcessor(4096, 1, 1);
    this.processor = proc;

    // 250ms 단위(16kHz * 0.25s = 4000 samples)로 묶어 바이너리 전송
    const FRAME_SAMPLES = 4000;
    proc.onaudioprocess = (ev) => {
      if (this.closed || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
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
    proc.connect(ctx.destination);
  }

  private stopMicCapture(): void {
    try {
      this.processor?.disconnect();
      this.sourceNode?.disconnect();
    } catch {
      /* ignore */
    }
    this.processor = null;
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
    this.stopMicCapture();
    if (this.ws) {
      try {
        if (this.ws.readyState === WebSocket.OPEN) {
          this.ws.send(JSON.stringify({ type: 'caption.flush' }));
        }
        this.ws.close();
      } catch {
        /* ignore */
      }
      this.ws = null;
    }
    this.opts.onStatusChange?.('closed');
  }
}
