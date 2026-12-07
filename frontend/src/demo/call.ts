/**
 * 통화 화면 — WebRTC 메시.
 *
 * ⚠️ 화면 코드라 자동 테스트가 없습니다. 판단은 전부
 * `src/lib/call/mesh.ts` 에 있고 24개 테스트로 검증됩니다.
 *
 * ⚠️⚠️ **이 파일은 실제 통화로 확인된 적이 없습니다.** 이 개발 환경에는
 * 네트워크가 없어 WebRTC 연결이 성립하지 않습니다. 서버 쪽 주선 규칙은
 * 테스트로 고정돼 있지만, 여기 `RTCPeerConnection` 배선이 맞는지는
 * `docs/09` 실험 6(사람 넷이 각자 PC 에서 30분)에서만 알 수 있습니다.
 */

import { bylineHtml } from '../lib/ui/byline.ts';
import { readStoredAudioPrefs } from '../lib/audio/prefs.ts';
import { isSessionExpired, loginUrlFor, safeApiBase, type Me } from '../lib/auth/session.ts';
import {
  CALL_AUDIO_CONSTRAINTS,
  callWarnings,
  captureProblems,
  classifyRemoteVideoKind,
  describeCall,
  describeMic,
  isPolitePeer,
  micToggleLabel,
  micTogglePressed,
  micOpen,
  describeMyCapture,
  describePeer,
  needsRecvOnlyAudio,
  planPeers,
  type PeerMediaMeta,
  type PeerState,
  type PeerView,
  type Roster,
  type RosterPeer,
} from '../lib/call/mesh.ts';
import { escapeHtml } from '../lib/html.ts';
import type { TrackHealth } from '../lib/lobby/room.ts';
import { tryGet, unreachableText } from '../lib/http/send.ts';
import { showNote } from '../lib/ui/failure.ts';
import { plainText } from '../lib/ui/plain.ts';
import { bootApp } from './pwa.ts';

const params = new URLSearchParams(location.search);
const isEmbedded = params.get('embedded') === '1' && window.parent !== window;
// ⚠️ 주소창의 `?api=` 를 그대로 쓰면 회의 음성이 어디로 가는지를 링크
// 하나로 바꿀 수 있다. safeApiBase 가 로컬에서만 통과시킨다.
const apiBase = safeApiBase(params.get('api'), location.origin);
const meetingId = Number(params.get('meeting') ?? '0');
// 헤드폰은 자기 신고다. 브라우저가 확인할 방법이 없다 (docs/15 §2.3).
const headphones = params.get('headphones') !== 'no';

const $ = (id: string): HTMLElement => {
  const el = document.getElementById(id);
  if (!el) throw new Error(`요소 없음: ${id}`);
  return el;
};

let me = 0;
let roster: RosterPeer[] = [];
let serverWarnings: string[] = [];
let micReady = false;
/** 내가 껐는가. `micReady` 와 **다른 값**입니다 — 켰는데 끈 상태가 있습니다. */
let micMuted = false;
/** 내 트랙의 서버 상태. `undefined` 는 "아직 녹음 안 함" 입니다 (결함 216). */
/* ⚠️ **칸을 골라 들고 있지 않습니다** (결함 404·368). 예전에는 `status`
   문자열만 들고 있어서, 서버가 같은 응답에 실어 보내는 `chunk_count`·
   `silent_ms` 를 화면이 **볼 수가 없었습니다** — 녹음 화면을 열기만 한
   사람에게 초록 「녹음 중입니다」를 띄운 이유입니다. 응답 줄을 통째로
   들고 판단은 `@lib` 이 합니다. */
let myTrack: TrackHealth | undefined;
/** 마이크 설정이 권장과 다른 것들. 토글할 때 다시 계산하지 않게 들고 있습니다. */
let micProblems: string[] = [];
let socket: WebSocket | null = null;
let wsClosedIntentionally = false;
let wsReconnectAttempts = 0;
let wsReconnectTimer: ReturnType<typeof setTimeout> | null = null;
let trackPollTimer: ReturnType<typeof setInterval> | null = null;
let localStream: MediaStream | null = null;
let localCamStream: MediaStream | null = null;
let localScreenStream: MediaStream | null = null;
let handRaised = false;
let localSpeaking = false;
let streamVersion = 0;
let meterCtx: AudioContext | null = null;

/** user_id → 연결. 메시라 사람 수만큼 있다. */
const peers = new Map<string, RTCPeerConnection>();
const peerJoinedAt = new Map<number, string>();
const states = new Map<number, PeerState>();
const makingOffer = new Map<number, boolean>();
const ignoreOffer = new Map<number, boolean>();
const negotiationReady = new Set<number>();
const pendingIce = new Map<number, RTCIceCandidateInit[]>();
const signalChains = new Map<number, Promise<void>>();
const remoteAudios = new Map<number, HTMLAudioElement>();
const ctrlChannels = new Map<number, RTCDataChannel>();
const camSenders = new Map<number, RTCRtpSender>();
const screenSenders = new Map<number, RTCRtpSender>();
const peerMediaMeta = new Map<number, PeerMediaMeta>();
const peerSpeaking = new Map<number, boolean>();
/** user_id → (track.id → MediaStream) */
const remoteVideoTracks = new Map<number, Map<string, MediaStream>>();

interface RemotePeerSnapshot {
  userId: number;
  name: string;
  state: PeerState;
  hasCamera: boolean;
  hasScreen: boolean;
  handRaised: boolean;
  micMuted: boolean;
  micReady: boolean;
  speaking: boolean;
}

interface CallBridge {
  setLocalCameraStream: (stream: MediaStream | null) => void;
  setLocalScreenStream: (stream: MediaStream | null) => void;
  setHandRaised: (raised: boolean) => void;
  getLocalCameraStream: () => MediaStream | null;
  getLocalScreenStream: () => MediaStream | null;
  getRemoteCameraStream: (userId: number) => MediaStream | null;
  getRemoteScreenStream: (userId: number) => MediaStream | null;
}

function activeVideoTrack(stream: MediaStream | null): MediaStreamTrack | null {
  if (!stream) return null;
  return stream.getVideoTracks().find((track) => track.readyState === 'live') ?? null;
}

function localMediaMeta(): PeerMediaMeta {
  const camTrack = activeVideoTrack(localCamStream);
  const screenTrack = activeVideoTrack(localScreenStream);
  return {
    cam: Boolean(camTrack),
    screen: Boolean(screenTrack),
    hand: handRaised,
    camTrackId: camTrack?.id ?? null,
    screenTrackId: screenTrack?.id ?? null,
    camStreamId: camTrack && localCamStream ? localCamStream.id : null,
    screenStreamId: screenTrack && localScreenStream ? localScreenStream.id : null,
    micMuted,
    micReady,
  };
}

function applyIncomingPeerMeta(userId: number, raw: unknown): void {
  if (!raw || typeof raw !== 'object') return;
  const parsed = raw as Partial<PeerMediaMeta>;
  const prev = peerMediaMeta.get(userId);
  const nextMuted = typeof parsed.micMuted === 'boolean' ? parsed.micMuted : (prev?.micMuted ?? false);
  const nextReady = typeof parsed.micReady === 'boolean' ? parsed.micReady : (prev?.micReady ?? true);
  peerMediaMeta.set(userId, {
    cam: Boolean(parsed.cam),
    screen: Boolean(parsed.screen),
    hand: Boolean(parsed.hand),
    camTrackId: typeof parsed.camTrackId === 'string' ? parsed.camTrackId : null,
    screenTrackId: typeof parsed.screenTrackId === 'string' ? parsed.screenTrackId : null,
    camStreamId: typeof parsed.camStreamId === 'string' ? parsed.camStreamId : null,
    screenStreamId: typeof parsed.screenStreamId === 'string' ? parsed.screenStreamId : null,
    micMuted: nextMuted,
    micReady: nextReady,
  });
  if (nextMuted || !nextReady) {
    peerSpeaking.set(userId, false);
  }
}

function resolveRemoteStreams(userId: number): {
  camera: MediaStream | null;
  screen: MediaStream | null;
} {
  const trackMap = remoteVideoTracks.get(userId);
  if (!trackMap || trackMap.size === 0) return { camera: null, screen: null };
  const meta = peerMediaMeta.get(userId);
  let camera: MediaStream | null = null;
  let screen: MediaStream | null = null;
  const unmatched: MediaStream[] = [];
  const activeEntries = [...trackMap.entries()].filter(([, stream]) => {
    const track = stream.getVideoTracks()[0];
    return Boolean(track && track.readyState === 'live' && !track.muted);
  });
  for (const [trackId, stream] of activeEntries) {
    const exactScreen =
      (meta?.screenStreamId && meta.screenStreamId === stream.id) ||
      (meta?.screenTrackId && meta.screenTrackId === trackId);
    const exactCam =
      (meta?.camStreamId && meta.camStreamId === stream.id) ||
      (meta?.camTrackId && meta.camTrackId === trackId);
    if (exactScreen) {
      if (!meta || meta.screen) screen = stream;
    } else if (exactCam) {
      if (!meta || meta.cam) camera = stream;
    } else {
      unmatched.push(stream);
    }
  }
  // ID 가 아직 매칭되지 않은 트랙이 남았더라도 카메라·화면공유가 서로 덮어쓰지 않게 배정한다 (QA-04).
  for (const stream of unmatched) {
    const fallbackKind = classifyRemoteVideoKind(
      stream.getVideoTracks()[0]?.id ?? '',
      meta,
      activeEntries.length,
      stream.id,
    );
    if (fallbackKind === 'screen' && !screen && (!meta || meta.screen)) {
      screen = stream;
    } else if (!camera && (!meta || meta.cam || !meta.screen)) {
      camera = stream;
    } else if (!screen && meta?.screen) {
      screen = stream;
    }
  }
  return { camera, screen };
}

function buildRemotePeerSnapshots(): RemotePeerSnapshot[] {
  return roster
    .filter((p) => p.user_id !== me)
    .map((p) => {
      const resolved = resolveRemoteStreams(p.user_id);
      const meta = peerMediaMeta.get(p.user_id);
      const peerMuted = Boolean(meta?.micMuted);
      const peerReady = meta?.micReady !== false;
      return {
        userId: p.user_id,
        name: p.name,
        state: states.get(p.user_id) ?? 'new',
        hasCamera: Boolean(resolved.camera),
        hasScreen: Boolean(resolved.screen),
        handRaised: Boolean(meta?.hand),
        micMuted: peerMuted,
        micReady: peerReady,
        speaking: !peerMuted && peerReady && Boolean(peerSpeaking.get(p.user_id)),
      };
    });
}

function notifyParentState(): void {
  if (!isEmbedded) return;
  const remotePeers = buildRemotePeerSnapshots();
  window.parent.postMessage(
    {
      type: 'teamflow-call-state',
      micReady,
      micMuted,
      localSpeaking: micReady && !micMuted && localSpeaking,
      camOn: Boolean(activeVideoTrack(localCamStream)),
      screenOn: Boolean(activeVideoTrack(localScreenStream)),
      handRaised,
      streamVersion,
      summary: $('summary').textContent ?? '',
      peerCount: remotePeers.length,
      remotePeers,
    },
    location.origin,
  );
}

let renderedVideoVersion = -1;

function renderVideoStage(): void {
  const stage = document.getElementById('video-stage');
  if (!stage) return;
  if (renderedVideoVersion === streamVersion) return;
  renderedVideoVersion = streamVersion;

  const cards: Array<{
    key: string;
    label: string;
    stream: MediaStream;
    muted: boolean;
    mirror: boolean;
    isScreen: boolean;
  }> = [];

  const mine = roster.find((p) => p.user_id === me);
  const myName = mine?.name ?? '나';
  if (activeVideoTrack(localScreenStream) && localScreenStream) {
    cards.push({
      key: 'local-screen',
      label: `${myName} (나) · 화면 공유`,
      stream: localScreenStream,
      muted: true,
      mirror: false,
      isScreen: true,
    });
  }
  for (const peer of roster.filter((p) => p.user_id !== me)) {
    const resolved = resolveRemoteStreams(peer.user_id);
    if (resolved.screen) {
      cards.push({
        key: `remote-screen-${peer.user_id}`,
        label: `${peer.name} · 화면 공유`,
        stream: resolved.screen,
        muted: true,
        mirror: false,
        isScreen: true,
      });
    }
  }
  if (activeVideoTrack(localCamStream) && localCamStream) {
    cards.push({
      key: 'local-cam',
      label: `${myName} (나)`,
      stream: localCamStream,
      muted: true,
      mirror: true,
      isScreen: false,
    });
  }
  for (const peer of roster.filter((p) => p.user_id !== me)) {
    const resolved = resolveRemoteStreams(peer.user_id);
    if (resolved.camera) {
      cards.push({
        key: `remote-cam-${peer.user_id}`,
        label: peer.name,
        stream: resolved.camera,
        muted: true,
        mirror: false,
        isScreen: false,
      });
    }
  }

  stage.innerHTML = '';
  stage.hidden = cards.length === 0;
  for (const card of cards) {
    const wrapper = document.createElement('div');
    wrapper.className = `media-card${card.isScreen ? ' media-card--screen' : ''}${card.mirror ? ' media-card--mirror' : ''}`;
    wrapper.dataset.mediaKey = card.key;
    const video = document.createElement('video');
    video.autoplay = true;
    video.playsInline = true;
    video.muted = card.muted;
    video.srcObject = card.stream;
    void video.play().catch(() => undefined);
    const tag = document.createElement('span');
    tag.className = 'media-card__tag';
    tag.textContent = card.label;
    wrapper.appendChild(video);
    wrapper.appendChild(tag);
    stage.appendChild(wrapper);
  }
}

function paintStandaloneMediaButtons(): void {
  const camBtn = document.getElementById('cam-toggle');
  if (camBtn) {
    const on = Boolean(activeVideoTrack(localCamStream));
    camBtn.textContent = on ? '카메라 끄기' : '카메라 켜기';
    camBtn.setAttribute('aria-pressed', String(on));
  }
  const screenBtn = document.getElementById('screen-toggle');
  if (screenBtn) {
    const on = Boolean(activeVideoTrack(localScreenStream));
    screenBtn.textContent = on ? '공유 중지' : '화면 공유';
    screenBtn.setAttribute('aria-pressed', String(on));
  }
}

function bumpVideoState(): void {
  streamVersion += 1;
  paintStandaloneMediaButtons();
  renderVideoStage();
  notifyParentState();
}

function sendCtrlMetaTo(userId: number): void {
  const serialized = JSON.stringify(localMediaMeta());
  const channel = ctrlChannels.get(userId);
  if (channel && channel.readyState === 'open') {
    try {
      channel.send(serialized);
    } catch {
      /* ignore closed channel races */
    }
  }
  // P2P 데이터채널 수립 전에도 음소거·손들기·카메라·화면공유 상태가 즉시 동기화되도록 WS 시그널도 함께 보낸다.
  send({ kind: 'meta', to: userId, payload: serialized });
}

function broadcastCtrlMeta(): void {
  const targets = new Set<number>([
    ...ctrlChannels.keys(),
    ...roster.filter((p) => p.user_id !== me).map((p) => p.user_id),
  ]);
  for (const userId of targets) {
    sendCtrlMetaTo(userId);
  }
}

function bindCtrlChannel(userId: number, channel: RTCDataChannel): void {
  ctrlChannels.set(userId, channel);
  channel.onopen = () => sendCtrlMetaTo(userId);
  if (channel.readyState === 'open') {
    sendCtrlMetaTo(userId);
  }
  channel.onmessage = (event) => {
    try {
      applyIncomingPeerMeta(userId, JSON.parse(String(event.data)));
      bumpVideoState();
      render();
    } catch {
      /* ignore malformed metadata */
    }
  };
  channel.onclose = () => {
    if (ctrlChannels.get(userId) === channel) ctrlChannels.delete(userId);
  };
}

async function negotiatePeer(userId: number, pc: RTCPeerConnection): Promise<void> {
  if (makingOffer.get(userId)) return;
  if (pc.signalingState === 'closed') return;
  try {
    makingOffer.set(userId, true);
    const offer = await pc.createOffer();
    if (pc.signalingState !== 'stable') return;
    await pc.setLocalDescription(offer);
    if (pc.localDescription) {
      send({ kind: 'offer', to: userId, payload: JSON.stringify(pc.localDescription) });
    }
  } catch {
    /* renegotiation glare will settle via remote offer */
  } finally {
    makingOffer.set(userId, false);
  }
}

function syncKindOnPeer(
  userId: number,
  pc: RTCPeerConnection,
  kind: 'cam' | 'screen',
  stream: MediaStream | null,
): boolean {
  const senderMap = kind === 'cam' ? camSenders : screenSenders;
  const existing = senderMap.get(userId);
  const track = activeVideoTrack(stream);
  if (track && stream) {
    if (existing) {
      void existing.replaceTrack(track).catch(() => undefined);
      return false;
    }
    senderMap.set(userId, pc.addTrack(track, stream));
    return true;
  }
  if (existing) {
    try {
      pc.removeTrack(existing);
    } catch {
      /* peer already closed */
    }
    senderMap.delete(userId);
    return true;
  }
  return false;
}

function setLocalCameraStream(next: MediaStream | null): void {
  if (localCamStream && localCamStream !== next) {
    for (const track of localCamStream.getTracks()) track.stop();
  }
  localCamStream = next;
  const track = activeVideoTrack(next);
  if (track) {
    track.addEventListener('ended', () => {
      if (localCamStream === next) setLocalCameraStream(null);
    });
  }
  broadcastCtrlMeta();
  for (const [key, pc] of peers.entries()) {
    const uid = Number(key);
    const needsNegotiation = syncKindOnPeer(uid, pc, 'cam', localCamStream);
    if (needsNegotiation && negotiationReady.has(uid)) void negotiatePeer(uid, pc);
  }
  bumpVideoState();
}

function setLocalScreenStream(next: MediaStream | null): void {
  if (localScreenStream && localScreenStream !== next) {
    for (const track of localScreenStream.getTracks()) track.stop();
  }
  localScreenStream = next;
  const track = activeVideoTrack(next);
  if (track) {
    track.addEventListener('ended', () => {
      if (localScreenStream === next) setLocalScreenStream(null);
    });
  }
  broadcastCtrlMeta();
  for (const [key, pc] of peers.entries()) {
    const uid = Number(key);
    const needsNegotiation = syncKindOnPeer(uid, pc, 'screen', localScreenStream);
    if (needsNegotiation && negotiationReady.has(uid)) void negotiatePeer(uid, pc);
  }
  bumpVideoState();
}

function setLocalHandRaised(raised: boolean): void {
  handRaised = raised;
  broadcastCtrlMeta();
  render();
}

async function toggleLocalCamera(): Promise<void> {
  if (activeVideoTrack(localCamStream)) {
    setLocalCameraStream(null);
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 1280 }, height: { ideal: 720 }, facingMode: 'user' },
      audio: false,
    });
    setLocalCameraStream(stream);
  } catch {
    say('카메라를 찾을 수 없거나 권한이 차단되어 있습니다.', true);
  }
}

async function toggleLocalScreenShare(): Promise<void> {
  if (activeVideoTrack(localScreenStream)) {
    setLocalScreenStream(null);
    return;
  }
  if (!navigator.mediaDevices?.getDisplayMedia) {
    say('이 브라우저에서는 화면 공유를 지원하지 않습니다.', true);
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getDisplayMedia({
      video: true,
      audio: false,
    });
    setLocalScreenStream(stream);
  } catch {
    say('화면 공유가 취소되었습니다.', false);
  }
}

(window as unknown as { __tfCallBridge?: CallBridge }).__tfCallBridge = {
  setLocalCameraStream,
  setLocalScreenStream,
  setHandRaised: setLocalHandRaised,
  getLocalCameraStream: () => localCamStream,
  getLocalScreenStream: () => localScreenStream,
  getRemoteCameraStream: (userId: number) => resolveRemoteStreams(userId).camera,
  getRemoteScreenStream: (userId: number) => resolveRemoteStreams(userId).screen,
};

// 공개 STUN 기본값 (docs/15 §3.2). 서버에서 ice_servers가 전달되면 그것으로 갱신된다.
const DEFAULT_ICE_SERVERS: RTCIceServer[] = [
  { urls: 'stun:stun.l.google.com:19302' },
];

let rtcConfig: RTCConfiguration = {
  iceServers: DEFAULT_ICE_SERVERS,
};

function goToLogin(): void {
  location.href = loginUrlFor(location.pathname + location.search);
}

/**
 * 통화 상태 한 줄.
 *
 * ⚠️ 예전에는 여기서 `textContent` 와 `className` 을 손으로 같이 썼습니다 —
 * `showNote` 를 **다시 만든 것**이었습니다. 색과 글자를 한 자리에서 정하는
 * 것까지는 같았지만 `hidden` 을 안 걸어서, 할 말이 없을 때도 빈 `<p>` 가
 * 남아 위쪽 여백 12px 을 계속 차지했습니다.
 *
 * ⚠️⚠️ **가드 셋(결함 92·98·104)이 이걸 못 봤습니다.** 셋 다 실패 문구가
 * **쓰는 그 줄에** 있는 모양을 찾는데, 여기서는 문구가 부르는 쪽에
 * 있습니다(`say('…못했습니다', true)`). 감싸는 함수는 넷째 모양입니다.
 */
function say(text: string, bad = false): void {
  showNote($('status'), text, bad ? 'bad' : 'plain');
}

// ══════════════════════════════════════════════════════════════
// 그리기
// ══════════════════════════════════════════════════════════════

function peerBadges(userId: number): string {
  const meta = peerMediaMeta.get(userId);
  const parts: string[] = [];
  if (meta?.hand) parts.push('<span class="badge">손 듦</span>');
  if (meta?.micReady === false) parts.push('<span class="badge">마이크 꺼짐</span>');
  else if (meta?.micMuted) parts.push('<span class="badge">음소거</span>');
  return parts.join('');
}

function render(): void {
  const views: PeerView[] = roster
    .filter((p) => p.user_id !== me)
    .map((p) => describePeer(p, states.get(p.user_id) ?? 'new'));

  $('summary').textContent = describeCall(views);

  const mine = roster.find((p) => p.user_id === me);
  const rows = [
    mine
      ? (() => {
          /* ⚠️ 여기 「이 기기에서 녹음됩니다」 가 **조건 없이** 박혀
             있었습니다 (결함 216). 통화에 있는 것과 녹음이 도는 것은 다른
             일이고, 아무것도 안 남는데 남는다고 말하고 있었습니다. */
          const capture = describeMyCapture(myTrack);
          return `<li><span class="face me" data-peer-face="${escapeHtml(String(me))}">${escapeHtml(mine.name.slice(0, 1))}</span>
           <span class="who"><span class="name">${escapeHtml(mine.name)} (나)</span>
           <span class="state ${capture.tone}">${escapeHtml(capture.label)}</span></span>
           ${handRaised ? '<span class="badge">손 듦</span>' : ''}${!micReady ? '<span class="badge">마이크 꺼짐</span>' : ''}${micReady && micMuted ? '<span class="badge">음소거</span>' : ''}${mine.headphones ? '' : '<span class="badge">헤드폰 없음</span>'}</li>`;
        })()
      : '',
    ...views.map(
      (p) => `<li><span class="face" data-peer-face="${escapeHtml(String(p.user_id))}">${escapeHtml(p.name.slice(0, 1))}</span>
        <span class="who"><span class="name">${escapeHtml(p.name)}</span>
        <span class="state ${p.tone}">${escapeHtml(p.label)}</span></span>
        ${peerBadges(p.user_id)}${p.headphones ? '' : '<span class="badge">헤드폰 없음</span>'}</li>`,
    ),
  ];
  $('peers').innerHTML = rows.join('');

  const problems = callWarnings(serverWarnings, views, micReady);
  $('warnings').innerHTML = problems
    .map((w) => `<li>${escapeHtml(plainText(w))}</li>`)
    .join('');
  notifyParentState();
}

// ══════════════════════════════════════════════════════════════
// 마이크
// ══════════════════════════════════════════════════════════════

async function openMic(options: { preserveMuted?: boolean } = {}): Promise<void> {
  const prevMuted = Boolean(options.preserveMuted && micMuted);
  for (const oldTrack of localStream?.getAudioTracks() ?? []) {
    oldTrack.stop();
  }
  localStream = null;
  try {
    const prefs = readStoredAudioPrefs();
    const audioConstraints: MediaTrackConstraints = {
      ...CALL_AUDIO_CONSTRAINTS,
      echoCancellation: prefs.echoCancellation,
      noiseSuppression: prefs.noiseSuppression,
      ...(prefs.inputDeviceId !== 'default' ? { deviceId: { ideal: prefs.inputDeviceId } } : {}),
    };
    localStream = await navigator.mediaDevices.getUserMedia({
      audio: audioConstraints,
    });
  } catch {
    micReady = false;
    micMuted = false;
    // ⚠️ 빨강이 아니라 **흙빛 + 행동 버튼**입니다 (design/redesign §통화).
    // 권한을 아직 안 준 것은 잘못이 아니라 대기 상태라, 빨갛게 쓰면
    // 사람은 통화가 고장 났다고 읽습니다. 할 일을 버튼으로 줍니다.
    paintMic();
    $('mic-retry').hidden = false;
    render();
    return;
  }
  $('mic-retry').hidden = true;

  micReady = true;
  micMuted = prevMuted;
  // 마이크가 열려야 토글할 것이 생긴다 (v2 F2 — 하단 컨트롤 바).
  // ⚠️ 드러내고 감추는 것은 이제 `paintMic` 한 곳입니다 (결함 277) —
  //    `disabled` 로 남겨 두면 안 열린 마이크에 「마이크 끄기 · 눌림」이
  //    붙은 채 흐려질 뿐입니다.
  const track = localStream.getAudioTracks()[0];
  if (track) {
    track.enabled = !micMuted;
    // 기존 recvonly 피어 연결이나 장치 교체 시 모든 피어에 새 마이크 트랙을 반영한다.
    for (const [key, pc] of peers.entries()) {
      const uid = Number(key);
      if (pc.signalingState === 'closed') continue;
      const audioTransceiver = pc
        .getTransceivers()
        .find((t) => t.receiver.track?.kind === 'audio' || t.sender.track?.kind === 'audio');
      if (audioTransceiver) {
        const wasRecvOnly =
          audioTransceiver.direction === 'recvonly' || audioTransceiver.direction === 'inactive';
        void audioTransceiver.sender.replaceTrack(track).catch(() => undefined);
        if (wasRecvOnly) {
          audioTransceiver.direction = 'sendrecv';
          if (negotiationReady.has(uid)) void negotiatePeer(uid, pc);
        }
      } else {
        pc.addTrack(track, localStream);
        if (negotiationReady.has(uid)) void negotiatePeer(uid, pc);
      }
    }
  }
  micProblems = captureProblems((track?.getSettings() ?? {}) as Record<string, unknown>);
  paintMic();

  meterFrom(localStream);
  render();
}

/**
 * 마이크 칸과 토글 버튼을 **한 곳에서** 다시 그린다.
 *
 * ⚠️ 예전에는 상태줄을 `openMic()` 이 한 번 쓰고, 토글은 버튼 글자만
 * 바꿨습니다. 그래서 껐는데도 상태줄이 「마이크가 켜졌습니다」였습니다
 * (결함 216). 같은 사실을 두 곳에서 쓰면 반드시 갈라집니다.
 */
function paintMic(): void {
  const state = !micReady ? 'off' : micMuted ? 'muted' : 'on';
  const note = describeMic(state, micProblems);
  showNote($('mic'), note.text, note.tone);
  // ⛔ **여기서 `micMuted` 만 보면 안 됩니다** (결함 277). 국면은 셋인데
  //    버튼을 둘로 그리면, 안 열린 마이크가 「마이크 끄기 · 눌림」이 됩니다 —
  //    바로 위 상태줄은 「아직 꺼져 있습니다」라고 말하는데. 판단은 `@lib`.
  $('mic-toggle').textContent = micToggleLabel(state);
  $('mic-toggle').setAttribute('aria-pressed', String(micTogglePressed(state)));
  $('mic-toggle').hidden = !micOpen(state);
  // 안 열린 마이크에 **한 칸도 안 찬 레벨 막대**가 누워 있었습니다.
  ($('level').parentElement as HTMLElement).hidden = !micOpen(state);
  if (state !== 'on') localSpeaking = false;
  broadcastCtrlMeta();
  notifyParentState();
}

/** ⚠️ 이게 없으면 마이크가 죽은 걸 회의가 끝난 뒤에 안다. */
function meterFrom(stream: MediaStream): void {
  void meterCtx?.close().catch(() => undefined);
  const context = new AudioContext();
  meterCtx = context;
  const analyser = context.createAnalyser();
  analyser.fftSize = 512;
  context.createMediaStreamSource(stream).connect(analyser);
  const buffer = new Uint8Array(analyser.frequencyBinCount);
  let lastSpeakNotify = 0;

  const tick = (): void => {
    if (meterCtx !== context) return;
    analyser.getByteTimeDomainData(buffer);
    let peak = 0;
    for (const value of buffer) peak = Math.max(peak, Math.abs(value - 128));
    $('level').style.width = `${Math.min(100, (peak / 128) * 240)}%`;
    const nowSpeaking = !micMuted && micReady && peak > 10;
    const face = me > 0 ? document.querySelector(`[data-peer-face="${me}"]`) : null;
    if (face) face.classList.toggle('speaking', nowSpeaking);
    if (nowSpeaking !== localSpeaking) {
      const now = performance.now();
      if (nowSpeaking || now - lastSpeakNotify > 220) {
        localSpeaking = nowSpeaking;
        lastSpeakNotify = now;
        notifyParentState();
      }
    }
    requestAnimationFrame(tick);
  };
  tick();
}

const peerMeters = new Map<number, AudioContext>();

function meterPeerFace(userId: number, stream: MediaStream): void {
  void peerMeters.get(userId)?.close().catch(() => undefined);
  try {
    const context = new AudioContext();
    peerMeters.set(userId, context);
    const analyser = context.createAnalyser();
    analyser.fftSize = 512;
    context.createMediaStreamSource(stream).connect(analyser);
    const buffer = new Uint8Array(analyser.frequencyBinCount);
    let lastNotify = 0;
    const tick = (): void => {
      if (peerMeters.get(userId) !== context) return;
      analyser.getByteTimeDomainData(buffer);
      let peak = 0;
      for (const value of buffer) peak = Math.max(peak, Math.abs(value - 128));
      const meta = peerMediaMeta.get(userId);
      const active = !meta?.micMuted && meta?.micReady !== false && peak > 10;
      const face = document.querySelector(`[data-peer-face="${userId}"]`);
      if (face) face.classList.toggle('speaking', active);
      const prev = Boolean(peerSpeaking.get(userId));
      if (active !== prev) {
        const now = performance.now();
        if (active || now - lastNotify > 220) {
          peerSpeaking.set(userId, active);
          lastNotify = now;
          notifyParentState();
        }
      }
      requestAnimationFrame(tick);
    };
    tick();
  } catch {
    // 합성 오디오 환경 등에서 AudioContext 제한 시 조용히 무시
  }
}

// ══════════════════════════════════════════════════════════════
// 메시
// ══════════════════════════════════════════════════════════════

function send(body: Record<string, unknown>): void {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(body));
}

function connectionFor(userId: number, initiate: boolean): RTCPeerConnection {
  const pc = new RTCPeerConnection(rtcConfig);
  peers.set(String(userId), pc);
  states.set(userId, 'connecting');
  makingOffer.set(userId, false);
  ignoreOffer.set(userId, false);
  pendingIce.set(userId, []);

  const localTracks = localStream?.getAudioTracks() ?? [];
  for (const track of localTracks) {
    pc.addTrack(track, localStream as MediaStream);
  }
  // ⚠️ **보낼 것이 없으면 협상 자체가 안 됩니다** (결함 221). 트랙 없이
  //    만든 offer 는 미디어 줄이 0개고 ICE 후보도 0개라 연결이 영영 안
  //    붙습니다 — 재서 확인했습니다(트랙 있으면 1개·2개). 받는 자리라도
  //    열어야 마이크 없는 사람이 **듣기는** 합니다.
  if (needsRecvOnlyAudio(localTracks.length)) {
    pc.addTransceiver('audio', { direction: 'recvonly' });
  }

  // 이미 켜져 있는 카메라·화면 공유 트랙이 있으면 초기 연결에 바로 싣는다.
  syncKindOnPeer(userId, pc, 'cam', localCamStream);
  syncKindOnPeer(userId, pc, 'screen', localScreenStream);

  // 피어 간 미디어 상태(카메라/화면공유 구분·손들기) 동기화 제어 채널
  if (initiate) {
    try {
      bindCtrlChannel(userId, pc.createDataChannel('tf-ctrl'));
    } catch {
      /* ignore if data channel unavailable */
    }
  }
  pc.ondatachannel = (event) => {
    if (event.channel.label === 'tf-ctrl') {
      bindCtrlChannel(userId, event.channel);
    }
  };

  pc.onicecandidate = (event) => {
    if (event.candidate) {
      send({ kind: 'ice', to: userId, payload: JSON.stringify(event.candidate) });
    }
  };
  pc.onconnectionstatechange = () => {
    states.set(userId, pc.connectionState as PeerState);
    if (pc.connectionState === 'connected') {
      negotiationReady.add(userId);
    }
    render();
  };
  pc.onnegotiationneeded = () => {
    if (!negotiationReady.has(userId)) return;
    void negotiatePeer(userId, pc);
  };
  pc.ontrack = (event) => {
    if (event.track.kind === 'video') {
      const stream = event.streams[0] ?? new MediaStream([event.track]);
      let map = remoteVideoTracks.get(userId);
      if (!map) {
        map = new Map<string, MediaStream>();
        remoteVideoTracks.set(userId, map);
      }
      map.set(event.track.id, stream);
      event.track.onended = () => {
        remoteVideoTracks.get(userId)?.delete(event.track.id);
        bumpVideoState();
      };
      event.track.onmute = () => {
        bumpVideoState();
      };
      event.track.onunmute = () => {
        bumpVideoState();
      };
      bumpVideoState();
      return;
    }
    // 소리는 화면에 안 보이는 <audio> 로 흘린다. 피어가 떠나면 정리할 수 있게 보관한다.
    const stream = event.streams[0] ?? new MediaStream([event.track]);
    const prevAudio = remoteAudios.get(userId);
    if (prevAudio) {
      prevAudio.pause();
      prevAudio.srcObject = null;
    }
    const audio = new Audio();
    audio.srcObject = stream;
    audio.autoplay = true;
    remoteAudios.set(userId, audio);
    void audio.play().catch(() => undefined);
    meterPeerFace(userId, stream);
  };

  if (initiate) {
    // ⚠️ 둘 다 offer 를 만들면 협상이 멈춘다(glare). `planPeers` 가
    // user_id 로 한 쪽만 고른다. 초기 협상 이후에는 Perfect Negotiation 으로 재협상한다.
    void negotiatePeer(userId, pc).then(() => {
      negotiationReady.add(userId);
    });
  }
  return pc;
}

function closePeer(userId: number): void {
  peers.get(String(userId))?.close();
  peers.delete(String(userId));
  peerJoinedAt.delete(userId);
  states.delete(userId);
  makingOffer.delete(userId);
  ignoreOffer.delete(userId);
  negotiationReady.delete(userId);
  pendingIce.delete(userId);
  signalChains.delete(userId);
  ctrlChannels.get(userId)?.close();
  ctrlChannels.delete(userId);
  camSenders.delete(userId);
  screenSenders.delete(userId);
  peerMediaMeta.delete(userId);
  peerSpeaking.delete(userId);
  remoteVideoTracks.delete(userId);
  const audio = remoteAudios.get(userId);
  if (audio) {
    audio.pause();
    audio.srcObject = null;
    remoteAudios.delete(userId);
  }
  void peerMeters.get(userId)?.close().catch(() => undefined);
  peerMeters.delete(userId);
  streamVersion += 1;
}

function applyRoster(next: Roster): void {
  if (next.ice_servers && Array.isArray(next.ice_servers) && next.ice_servers.length > 0) {
    rtcConfig = { ...rtcConfig, iceServers: next.ice_servers };
  }
  roster = next.peers;
  serverWarnings = next.warnings ?? [];

  // 빠른 새로고침(rejoin)으로 같은 user_id 의 joined_at 이 바뀐 경우 기존 PC 를 닫고 다시 협상한다.
  for (const peer of roster) {
    if (peer.user_id === me) continue;
    const prevJoined = peerJoinedAt.get(peer.user_id);
    if (prevJoined && prevJoined !== peer.joined_at && peers.has(String(peer.user_id))) {
      closePeer(peer.user_id);
    }
  }

  const open = new Set([...peers.keys()].map(Number));
  for (const action of planPeers(roster, me, open)) {
    if (action.type === 'open') {
      const peerInfo = roster.find((p) => p.user_id === action.user_id);
      if (peerInfo) peerJoinedAt.set(action.user_id, peerInfo.joined_at);
      connectionFor(action.user_id, action.initiate);
      sendCtrlMetaTo(action.user_id);
    } else {
      closePeer(action.user_id);
    }
  }
  renderVideoStage();
  render();
}

async function flushPendingIce(userId: number, pc: RTCPeerConnection): Promise<void> {
  const queued = pendingIce.get(userId);
  if (!queued || queued.length === 0) return;
  pendingIce.set(userId, []);
  for (const candidate of queued) {
    await pc.addIceCandidate(candidate).catch(() => undefined);
  }
}

function enqueueSignal(from: number, task: () => Promise<void>): void {
  const prev = signalChains.get(from) ?? Promise.resolve();
  const next = prev.then(task, task).catch(() => undefined);
  signalChains.set(from, next);
}

async function handleSignal(body: Record<string, unknown>): Promise<void> {
  const from = Number(body.from);
  if (!Number.isInteger(from) || from <= 0) return;
  if (body.kind === 'meta') {
    try {
      applyIncomingPeerMeta(from, JSON.parse(String(body.payload)));
      bumpVideoState();
      render();
    } catch {
      /* ignore malformed metadata */
    }
    return;
  }
  let payload: unknown;
  try {
    payload = JSON.parse(String(body.payload));
  } catch {
    return;
  }
  const pc = peers.get(String(from)) ?? connectionFor(from, false);
  if (pc.signalingState === 'closed') return;

  if (body.kind === 'offer') {
    const offerCollision =
      Boolean(makingOffer.get(from)) || pc.signalingState !== 'stable';
    const polite = isPolitePeer(me, from);
    const ignore = !polite && offerCollision;
    ignoreOffer.set(from, ignore);
    if (ignore) return;
    try {
      if (offerCollision && pc.signalingState === 'have-local-offer') {
        await pc.setLocalDescription({ type: 'rollback' });
      }
      await pc.setRemoteDescription(payload as RTCSessionDescriptionInit);
      await flushPendingIce(from, pc);
      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);
      negotiationReady.add(from);
      send({ kind: 'answer', to: from, payload: JSON.stringify(pc.localDescription ?? answer) });
    } catch {
      /* renegotiation race handled by next stable offer */
    }
  } else if (body.kind === 'answer') {
    if (pc.signalingState !== 'have-local-offer') return;
    try {
      await pc.setRemoteDescription(payload as RTCSessionDescriptionInit);
      await flushPendingIce(from, pc);
      negotiationReady.add(from);
    } catch {
      /* stale answer */
    }
  } else if (body.kind === 'ice') {
    if (ignoreOffer.get(from)) return;
    if (!pc.remoteDescription) {
      const queued = pendingIce.get(from) ?? [];
      queued.push(payload as RTCIceCandidateInit);
      pendingIce.set(from, queued);
      return;
    }
    await pc.addIceCandidate(payload as RTCIceCandidateInit).catch(() => undefined);
  }
}

function onSignal(body: Record<string, unknown>): void {
  const from = Number(body.from);
  if (!Number.isInteger(from) || from <= 0) return;
  if (body.kind === 'meta') {
    void handleSignal(body);
    return;
  }
  enqueueSignal(from, () => handleSignal(body));
}

function openSocket(): void {
  if (wsReconnectTimer !== null) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const base = apiBase || `${scheme}://${location.host}`;
  const wsBase = base.replace(/^http/, 'ws');
  const ws = new WebSocket(
    `${wsBase}/api/meetings/${meetingId}/call?headphones=${headphones ? 'yes' : 'no'}`,
  );
  socket = ws;

  ws.onopen = () => {
    if (socket !== ws) return;
    wsReconnectAttempts = 0;
    say('', false);
  };

  ws.onmessage = (event) => {
    if (socket !== ws) return;
    let body: Record<string, unknown>;
    try {
      body = JSON.parse(event.data as string) as Record<string, unknown>;
    } catch {
      return;
    }
    if (body.kind === 'roster') return applyRoster(body as unknown as Roster);
    if (body.kind === 'rejected') {
      wsClosedIntentionally = true;
      return say(String(body.reason ?? '통화에 들어가지 못했습니다'), true);
    }
    if (body.kind === 'refused') return say(String(body.reason ?? ''), true);
    onSignal(body);
  };
  ws.onclose = () => {
    if (socket !== ws || wsClosedIntentionally) return;
    // ⚠️ 조용히 닫히면 화면은 통화 중인 줄 안다. 지수 백오프로 자동 재연결을 시도한다.
    wsReconnectAttempts += 1;
    const delayMs = Math.min(15_000, 1000 * 2 ** (wsReconnectAttempts - 1));
    $('summary').textContent = '통화 연결이 잠시 끊겼습니다. 다시 연결하는 중…';
    say(`연결이 닫혔습니다. ${Math.round(delayMs / 1000)}초 뒤 자동으로 다시 붙습니다.`, true);
    wsReconnectTimer = setTimeout(() => {
      if (!wsClosedIntentionally) openSocket();
    }, delayMs);
  };
}

// ══════════════════════════════════════════════════════════════
// 버튼
// ══════════════════════════════════════════════════════════════

if (isEmbedded) {
  window.addEventListener('message', (event: MessageEvent) => {
    if (event.origin !== location.origin || event.source !== window.parent) return;
    const data = event.data as { type?: string; action?: string; value?: boolean } | null;
    if (!data || data.type !== 'teamflow-call-cmd') return;
    if (data.action === 'toggle-mic') {
      const track = localStream?.getAudioTracks()[0];
      if (!track) {
        void openMic();
        return;
      }
      track.enabled = !track.enabled;
      micMuted = !track.enabled;
      paintMic();
      return;
    }
    if (data.action === 'retry-mic') {
      void openMic();
      return;
    }
    if (data.action === 'toggle-cam') {
      void toggleLocalCamera();
      return;
    }
    if (data.action === 'toggle-screen') {
      void toggleLocalScreenShare();
      return;
    }
    if (data.action === 'toggle-hand') {
      setLocalHandRaised(!handRaised);
      return;
    }
    if (data.action === 'set-hand' && typeof data.value === 'boolean') {
      setLocalHandRaised(data.value);
      return;
    }
    if (data.action === 'reload-mic') {
      void openMic({ preserveMuted: true });
    }
  });
}

document.getElementById('cam-toggle')?.addEventListener('click', () => void toggleLocalCamera());
document.getElementById('screen-toggle')?.addEventListener('click', () => void toggleLocalScreenShare());

$('record').addEventListener('click', () => {
  if (isEmbedded) {
    window.parent.postMessage({ type: 'teamflow-call-action', action: 'open-record' }, location.origin);
    return;
  }
  window.open(`/?meeting=${meetingId}`, '_blank');
});

// 권한 대기 상태의 행동 버튼 — 다시 getUserMedia 를 시도한다.
$('mic-retry').addEventListener('click', () => void openMic());

// 마이크 토글 (v2 F2). 트랙을 닫지 않고 `enabled` 만 뒤집는다 — 닫으면
// 다시 켤 때 권한 절차부터 다시 밟아야 하고, 통화 연결도 다시 협상한다.
$('mic-toggle').addEventListener('click', () => {
  const track = localStream?.getAudioTracks()[0];
  if (!track) return;
  track.enabled = !track.enabled;
  micMuted = !track.enabled;
  // ⚠️ 버튼 글자만 바꾸지 않습니다 — 위 상태줄도 같은 사실을 말합니다.
  paintMic();
});

function cleanupAllCallMedia(): void {
  wsClosedIntentionally = true;
  if (wsReconnectTimer !== null) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  if (trackPollTimer !== null) {
    clearInterval(trackPollTimer);
    trackPollTimer = null;
  }
  socket?.close();
  socket = null;
  for (const key of [...peers.keys()]) closePeer(Number(key));
  for (const ctx of peerMeters.values()) void ctx.close().catch(() => undefined);
  peerMeters.clear();
  for (const audio of remoteAudios.values()) {
    audio.pause();
    audio.srcObject = null;
  }
  remoteAudios.clear();
  void meterCtx?.close().catch(() => undefined);
  meterCtx = null;
  for (const track of localStream?.getAudioTracks() ?? []) track.stop();
  localStream = null;
  for (const track of localCamStream?.getTracks() ?? []) track.stop();
  localCamStream = null;
  for (const track of localScreenStream?.getTracks() ?? []) track.stop();
  localScreenStream = null;
}

window.addEventListener('pagehide', cleanupAllCallMedia);

$('leave').addEventListener('click', () => {
  cleanupAllCallMedia();
  if (isEmbedded) {
    window.parent.postMessage(
      { type: 'teamflow-call-action', action: 'leave', meetingId },
      location.origin,
    );
    return;
  }
  location.href = `/app/meeting/${meetingId}/lobby`;
});

async function fetchIceServers(): Promise<void> {
  if (!meetingId) return;
  const response = await tryGet(`${apiBase}/api/meetings/${meetingId}/call/ice-servers`);
  if (response === null || !response.ok) return;
  const data = (await response.json()) as { ice_servers?: RTCIceServer[] };
  if (data.ice_servers && Array.isArray(data.ice_servers) && data.ice_servers.length > 0) {
    rtcConfig = { ...rtcConfig, iceServers: data.ice_servers };
  }
}

async function start(): Promise<void> {
  // ⚠️ 닿지 못한 것을 로그인 만료로 읽으면 안 됩니다 (결함 102).
  // me 조회·ICE 조회·마이크 초기화를 병렬로 시작해 다자 통화 초기 수립 지연(QA-11)을 줄인다.
  const [response] = await Promise.all([
    tryGet(`${apiBase}/api/auth/me`),
    fetchIceServers(),
    openMic(),
  ]);
  if (response === null) {
    showNote($('mic'), unreachableText('통화에 들어가지 못했습니다'));
    return;
  }
  if (isSessionExpired(response.status) || !response.ok) {
    goToLogin();
    return;
  }
  const who = (await response.json()) as Me;
  me = who.user_id;
  $('sub').innerHTML = bylineHtml(who.name, '참여 중');
  $('sub').hidden = false;

  openSocket();
  // 소켓 연결을 막지 않고 비동기로 트랙 상태를 조회한다.
  void pollMyTrack();
}

void start();

/**
 * 내 트랙이 서버에 있는가 — **물어봐야 압니다** (결함 216).
 *
 * ⚠️ 예전에는 안 묻고 「이 기기에서 녹음됩니다」 라고 단언했습니다. 통화에
 * 있는 것과 녹음이 도는 것은 다른 일이고, 녹음은 다른 화면에서 시작합니다.
 *
 * ⚠️ 로비와 같은 주기(5초)입니다 — 새 숫자를 지어내지 않습니다. 실패하면
 * **값을 안 바꿉니다**: 한 번 못 물어봤다고 「아직 녹음 안 함」 으로
 * 뒤집으면, 녹음 중인 사람에게 안 되고 있다고 말하게 됩니다.
 */
async function pollMyTrack(): Promise<void> {
  if (!meetingId || !me) return;
  const response = await tryGet(`${apiBase}/api/meetings/${meetingId}/tracks`);
  if (response === null || !response.ok) return;
  const body = (await response.json()) as { tracks?: TrackHealth[] };
  const mine = (body.tracks ?? []).find((t) => t.user_id === me);
  // ⚠️ 다시 그릴지는 **화면이 읽는 값**으로 정합니다. `status` 만 비교하면
  //    조각이 끊긴 것(`silent_ms` 만 자람)이 영영 안 그려집니다.
  const before = JSON.stringify(describeMyCapture(myTrack));
  myTrack = mine;
  if (JSON.stringify(describeMyCapture(myTrack)) === before) return;
  render();
}

// ⚠️ `me` 가 정해진 뒤에야 뜻이 있습니다. `start()` 가 채웁니다.
trackPollTimer = setInterval(() => void pollMyTrack(), 5000);

// v2 F2 — 컨텍스트 바와 레일을 회의로 잇는다 (index.html 의 짝과 같은 역할).
async function fillShellContext(): Promise<void> {
  if (!meetingId) return;
  const response = await tryGet(`${apiBase}/api/meetings/${meetingId}`);
  if (response === null || !response.ok) return;
  const meeting = (await response.json()) as { title: string | null; project_id: number };
  if (meeting.title) $('ctx-title').textContent = `통화 — ${meeting.title}`;
  ($('rail-kanban') as HTMLAnchorElement).href = `/app/project/${meeting.project_id}/kanban`;
  ($('rail-contrib') as HTMLAnchorElement).href = `/app/project/${meeting.project_id}/contributions`;
  ($('rail-settings') as HTMLAnchorElement).href = `/app/project/${meeting.project_id}/settings/role`;
}
void fillShellContext();

// 서비스 워커 등록 + 설치 안내. 안 부르면 sw.js 는 그냥 놓인 파일이다.
bootApp();
