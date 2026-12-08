import * as Dialog from '@radix-ui/react-dialog';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  useConsent,
  useLobbyMutations,
  useMe,
  useMeeting,
  useMeetings,
  usePreMeetingBrief,
  useSettingsMutations,
  useTracks,
} from '../api/hooks.ts';
import {
  buildCaptionsSrt,
  CAPTION_SOURCE_LANGUAGES,
  CAPTION_TARGET_LANGUAGES,
  formatCaptionClock,
  LiveCaptionClient,
  type CaptionEntry,
  type LiveCaptionStatus,
} from '../lib/liveCaptions.ts';
import { apiFailureText } from '../api/client.ts';
import { confirmAction } from './ConfirmDialog.tsx';
import { PreMeetingBriefCard } from './PreMeetingBriefCard.tsx';
import {
  AUDIO_PREFS_KEY,
  defaultAudioPrefs,
  parseAudioPrefs,
  scaleMicLevel,
  type AudioPrefs,
} from '@lib/audio/prefs.ts';
import { describeMeetingWhen } from '@lib/home/next.ts';
import { describeCaptureMode, EXTRA_CONSENTS } from '@lib/lobby/room.ts';
import { meetingLabel } from '@lib/ui/naming.ts';
import {
  getCallLaunch,
  publishCallLaunch as publish,
  registerCallRecordingChecker,
  subscribeCallLaunch as subscribe,
  triggerInstantCall,
  type CallLaunch as Launch,
} from '../lib/callStageStore.ts';
import { readAutoConsent, writeAutoConsent } from '../lib/consentPrefs.ts';
import { ChatWorkspace } from './ChatWorkspace.tsx';
import { Problem } from './Problem.tsx';

export { triggerInstantCall };

function readAudioPrefs(): AudioPrefs {
  try {
    return parseAudioPrefs(window.localStorage.getItem(AUDIO_PREFS_KEY));
  } catch {
    return defaultAudioPrefs();
  }
}

function writeAudioPrefs(prefs: AudioPrefs): void {
  try {
    window.localStorage.setItem(AUDIO_PREFS_KEY, JSON.stringify(prefs));
  } catch {
    /* ignore storage quota failures */
  }
}

/** 라우터 바깥에 한 번만 마운트해 화면 이동으로 장치가 끊기지 않게 합니다. */
export function CallStageModal({
  onNavigate,
}: {
  onNavigate?: (to: string) => void;
} = {}) {
  const state = useSyncExternalStore(subscribe, getCallLaunch);
  const { data: me } = useMe();
  useEffect(() => {
    if (me === null) publish(null);
  }, [me]);
  if (!state || !me) return null;
  return (
    <MeetingRoom
      key={state.projectId}
      state={state}
      userName={me.name}
      userId={me.user_id}
      onNavigate={onNavigate}
    />
  );
}

interface RemotePeerState {
  userId: number;
  name: string;
  state: string;
  hasCamera: boolean;
  hasScreen: boolean;
  handRaised: boolean;
  micMuted?: boolean;
  micReady?: boolean;
  speaking?: boolean;
}

interface CallBridgeApi {
  setLocalCameraStream: (stream: MediaStream | null) => void;
  setLocalScreenStream: (stream: MediaStream | null) => void;
  setHandRaised: (raised: boolean) => void;
  getLocalCameraStream?: () => MediaStream | null;
  getLocalScreenStream?: () => MediaStream | null;
  getRemoteCameraStream: (userId: number) => MediaStream | null;
  getRemoteScreenStream: (userId: number) => MediaStream | null;
}

function StreamVideo({
  stream,
  muted = true,
  className,
  version,
}: {
  stream: MediaStream | null;
  muted?: boolean;
  className?: string;
  version?: number;
}) {
  const ref = useRef<HTMLVideoElement | null>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (el.srcObject !== stream) {
      el.srcObject = stream;
    }
    if (stream) {
      void el.play().catch(() => undefined);
    }
  }, [stream, version]);
  return <video ref={ref} autoPlay playsInline muted={muted} className={className} />;
}

function consentBadge(recording: boolean | null): { text: string; tone: string } {
  if (recording === true) return { text: '동의', tone: 'dc-badge dc-badge--ok' };
  if (recording === false) return { text: '거부', tone: 'dc-badge dc-badge--live' };
  return { text: '대기', tone: 'dc-badge' };
}

function MeetingRoom({
  state,
  userId,
  userName,
  onNavigate,
}: {
  state: NonNullable<Launch>;
  userId: number;
  userName: string;
  onNavigate?: (to: string) => void;
}) {
  const queryClient = useQueryClient();
  const [meetingId, setMeetingId] = useState<number>();
  const [draftTitle, setDraftTitle] = useState('');
  const [draftMode, setDraftMode] = useState<'multitrack' | 'single'>(
    state.initialMode ?? 'multitrack',
  );
  const [started, setStarted] = useState(false);
  const [joining, setJoining] = useState(false);
  const [autoConsent, setAutoConsent] = useState<boolean>(() => readAutoConsent());
  const autoConsentedMeetingRef = useRef<number | null>(null);
  const [tab, setTab] = useState<'call' | 'record' | 'chat' | 'captions'>('call');
  const [captionsOn, setCaptionsOn] = useState(false);
  const [captionStatus, setCaptionStatus] = useState<LiveCaptionStatus>('closed');
  const [captionSourceLang, setCaptionSourceLang] = useState('auto');
  const [captionTargetLang, setCaptionTargetLang] = useState('none');
  const [captionDisplayMode, setCaptionDisplayMode] = useState<'both' | 'translated' | 'hidden'>('both');
  const [captionEntries, setCaptionEntries] = useState<CaptionEntry[]>([]);
  const [captionArchiveCount, setCaptionArchiveCount] = useState(0);
  const [captionSlow, setCaptionSlow] = useState(false);
  const [captionNowTick, setCaptionNowTick] = useState(() => Date.now());
  const captionArchiveRef = useRef<CaptionEntry[]>([]);
  const captionClientRef = useRef<LiveCaptionClient | null>(null);
  const captionLogRef = useRef<HTMLDivElement | null>(null);
  const captionPinnedRef = useRef(true);
  const preBrief = usePreMeetingBrief(state.projectId);
  const [problem, setProblem] = useState<string | null>(null);
  const [mediaNote, setMediaNote] = useState<string | null>(null);
  const [camOn, setCamOn] = useState(false);
  const [screenOn, setScreenOn] = useState(false);
  const [handRaised, setHandRaised] = useState(false);
  const [audioPanelOpen, setAudioPanelOpen] = useState(false);
  const [engineExpanded, setEngineExpanded] = useState(false);
  const [selectedScreenId, setSelectedScreenId] = useState<'me' | number | null>(null);
  const [callState, setCallState] = useState<{
    micReady: boolean;
    micMuted: boolean;
    localSpeaking: boolean;
    summary: string;
    peerCount: number;
    streamVersion: number;
    remotePeers: RemotePeerState[];
  }>({
    micReady: false,
    micMuted: false,
    localSpeaking: false,
    summary: '통화 연결을 준비하는 중입니다…',
    peerCount: 0,
    streamVersion: 0,
    remotePeers: [],
  });
  const [audioPrefs, setAudioPrefs] = useState<AudioPrefs>(() => readAudioPrefs());
  const [mics, setMics] = useState<MediaDeviceInfo[]>([]);
  const [testingMic, setTestingMic] = useState(false);
  const [micLevel, setMicLevel] = useState(0);

  const titleRef = useRef<HTMLHeadingElement | null>(null);
  const callFrameRef = useRef<HTMLIFrameElement | null>(null);
  const recordFrameRef = useRef<HTMLIFrameElement | null>(null);
  const camStreamRef = useRef<MediaStream | null>(null);
  const screenStreamRef = useRef<MediaStream | null>(null);
  const camBusyRef = useRef(false);
  const screenBusyRef = useRef(false);
  const mediaGenRef = useRef(0);
  const micGainRef = useRef(audioPrefs.micGain);
  micGainRef.current = audioPrefs.micGain;
  const micTestStreamRef = useRef<MediaStream | null>(null);
  const micTestCtxRef = useRef<AudioContext | null>(null);
  const micTestRafRef = useRef(0);
  const micTestGenRef = useRef(0);

  // 실시간 자막·번역 WebSocket 수명 관리 (사용자가 실시간 자막을 켰을 때만 연결)
  useEffect(() => {
    if (!started || !captionsOn || meetingId === undefined) {
      captionClientRef.current?.stop();
      captionClientRef.current = null;
      setCaptionSlow(false);
      return;
    }
    const client = new LiveCaptionClient({
      wsUrl: `/api/meetings/${meetingId}/captions`,
      sourceLang: captionSourceLang,
      targetLang: captionTargetLang,
      captureMic: true,
      inputDeviceId: audioPrefs.inputDeviceId,
      muted: callState.micMuted,
      onSlowConnection: (slow) => setCaptionSlow(slow),
      onStatusChange: (nextStatus, detail) => {
        setCaptionStatus(nextStatus);
        if ((nextStatus === 'error' || nextStatus === 'reconnecting') && detail) {
          setMediaNote(detail);
        } else if (nextStatus === 'connected') {
          setMediaNote(null);
        }
      },
      onCaption: (entry) => {
        setCaptionNowTick(Date.now());
        if (entry.isFinal) {
          const arc = captionArchiveRef.current;
          const aIdx = arc.findIndex(
            (item) => item.segmentId === entry.segmentId && item.speakerId === entry.speakerId,
          );
          if (aIdx !== -1) arc[aIdx] = entry;
          else arc.push(entry);
          setCaptionArchiveCount(arc.length);
        }
        setCaptionEntries((prev) => {
          const idx = prev.findIndex(
            (item) => item.segmentId === entry.segmentId && item.speakerId === entry.speakerId,
          );
          if (idx !== -1) {
            const next = prev.slice();
            next[idx] = entry;
            return next;
          }
          return [...prev.slice(-199), entry];
        });
      },
    });
    captionClientRef.current = client;
    void client.start();
    return () => {
      client.stop();
      captionClientRef.current = null;
    };
  }, [started, captionsOn, meetingId, audioPrefs.inputDeviceId]);

  // CAP-001 (P0): 통화 음소거 상태를 실시간 자막 마이크 캡처에 즉시 동기화한다.
  useEffect(() => {
    captionClientRef.current?.setMuted(callState.micMuted);
  }, [callState.micMuted]);

  // 8초 무발화 시 오버레이 자동 페이드를 위한 경량 타이머 (CAP-003)
  useEffect(() => {
    if (!captionsOn) return;
    const id = window.setInterval(() => setCaptionNowTick(Date.now()), 2000);
    return () => window.clearInterval(id);
  }, [captionsOn]);

  // CAP-010: 자막 로그 하단 고정 자동 스크롤 (사용자가 위로 스크롤한 경우 일시정지)
  useEffect(() => {
    const el = captionLogRef.current;
    if (!el || !captionPinnedRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [captionEntries, tab]);

  // FE-016: 같은 프로젝트 최소화 중 대면/온라인 모드로 재열기 시 initialMode 반영
  useEffect(() => {
    if (!started && state.initialMode) {
      setDraftMode(state.initialMode);
    }
  }, [started, state.initialMode]);

  useEffect(() => {
    captionClientRef.current?.updateConfig({
      sourceLang: captionSourceLang,
      targetLang: captionTargetLang,
    });
  }, [captionSourceLang, captionTargetLang]);

  const downloadCaptionsSrt = () => {
    const source =
      captionArchiveRef.current.length > 0 ? captionArchiveRef.current : captionEntries;
    const srt = buildCaptionsSrt(source, captionTargetLang);
    if (!srt) return;
    const blob = new Blob([srt], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `teamflow-meeting-${meetingId ?? 'live'}-captions.srt`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const getCallBridge = useCallback((): CallBridgeApi | null => {
    try {
      const win = callFrameRef.current?.contentWindow as
        | (Window & { __tfCallBridge?: CallBridgeApi })
        | null
        | undefined;
      return win?.__tfCallBridge ?? null;
    } catch {
      return null;
    }
  }, []);

  const stopMicTest = useCallback(() => {
    micTestGenRef.current += 1;
    cancelAnimationFrame(micTestRafRef.current);
    micTestStreamRef.current?.getTracks().forEach((t) => t.stop());
    micTestStreamRef.current = null;
    void micTestCtxRef.current?.close().catch(() => undefined);
    micTestCtxRef.current = null;
    setTestingMic(false);
    setMicLevel(0);
  }, []);

  const stopAllMedia = useCallback(() => {
    mediaGenRef.current += 1;
    const bridge = getCallBridge();
    bridge?.setLocalCameraStream(null);
    bridge?.setLocalScreenStream(null);
    camStreamRef.current?.getTracks().forEach((t) => t.stop());
    camStreamRef.current = null;
    screenStreamRef.current?.getTracks().forEach((t) => t.stop());
    screenStreamRef.current = null;
    setCamOn(false);
    setScreenOn(false);
    stopMicTest();
  }, [getCallBridge, stopMicTest]);

  const sendCallCmd = useCallback(
    (
      action: 'toggle-mic' | 'retry-mic' | 'reload-mic' | 'set-hand',
      value?: boolean,
    ) => {
      callFrameRef.current?.contentWindow?.postMessage(
        { type: 'teamflow-call-cmd', action, ...(value !== undefined ? { value } : {}) },
        window.location.origin,
      );
    },
    [],
  );

  const refreshMics = useCallback(async () => {
    if (!navigator.mediaDevices?.enumerateDevices) return;
    try {
      const list = await navigator.mediaDevices.enumerateDevices();
      setMics(list.filter((d) => d.kind === 'audioinput' && d.deviceId !== ''));
    } catch {
      /* ignore enumeration failures */
    }
  }, []);

  const probeMicListWithPermission = useCallback(async () => {
    setMediaNote(null);
    if (!navigator.mediaDevices?.getUserMedia) {
      setMediaNote('이 브라우저에서는 마이크 장치 목록을 불러올 수 없습니다.');
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((t) => t.stop());
      await refreshMics();
      sendCallCmd('retry-mic');
      setMediaNote('마이크 장치 목록을 갱신했습니다.');
    } catch {
      setMediaNote('마이크 권한을 허용하면 연결된 마이크 이름을 확인할 수 있습니다.');
    }
  }, [refreshMics, sendCallCmd]);

  const updateAudioPref = <K extends keyof AudioPrefs>(key: K, value: AudioPrefs[K]) => {
    setAudioPrefs((prev) => {
      const next = { ...prev, [key]: value };
      writeAudioPrefs(next);
      return next;
    });
    if (key !== 'micGain') {
      sendCallCmd('reload-mic');
    }
  };

  const toggleMicTest = async () => {
    if (testingMic) {
      stopMicTest();
      return;
    }
    setMediaNote(null);
    if (!navigator.mediaDevices?.getUserMedia) {
      setMediaNote('이 브라우저에서는 마이크 점검을 지원하지 않습니다.');
      return;
    }
    const gen = ++micTestGenRef.current;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: audioPrefs.echoCancellation,
          noiseSuppression: audioPrefs.noiseSuppression,
          ...(audioPrefs.inputDeviceId !== 'default'
            ? { deviceId: { ideal: audioPrefs.inputDeviceId } }
            : {}),
        },
      });
      if (micTestGenRef.current !== gen) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      micTestStreamRef.current = stream;
      const ctx = new AudioContext();
      micTestCtxRef.current = ctx;
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      ctx.createMediaStreamSource(stream).connect(analyser);
      const buf = new Float32Array(analyser.fftSize);
      setTestingMic(true);
      const tick = () => {
        if (micTestGenRef.current !== gen) return;
        analyser.getFloatTimeDomainData(buf);
        setMicLevel(scaleMicLevel(buf, micGainRef.current));
        micTestRafRef.current = requestAnimationFrame(tick);
      };
      tick();
    } catch {
      stopMicTest();
      setMediaNote('마이크 권한이 차단되어 점검할 수 없습니다. 브라우저 주소창에서 권한을 확인해 주세요.');
    }
  };

  const toggleCamera = async () => {
    setMediaNote(null);
    if (camOn) {
      mediaGenRef.current += 1;
      getCallBridge()?.setLocalCameraStream(null);
      camStreamRef.current?.getTracks().forEach((t) => t.stop());
      camStreamRef.current = null;
      setCamOn(false);
      return;
    }
    if (camBusyRef.current) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      setMediaNote('이 브라우저에서는 카메라를 지원하지 않습니다.');
      return;
    }
    camBusyRef.current = true;
    const gen = mediaGenRef.current;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 1280 }, height: { ideal: 720 }, facingMode: 'user' },
        audio: false,
      });
      if (mediaGenRef.current !== gen) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      camStreamRef.current = stream;
      stream.getVideoTracks()[0]?.addEventListener('ended', () => {
        if (camStreamRef.current === stream) {
          getCallBridge()?.setLocalCameraStream(null);
          camStreamRef.current = null;
          setCamOn(false);
        }
      });
      getCallBridge()?.setLocalCameraStream(stream);
      setCamOn(true);
    } catch {
      setCamOn(false);
      setMediaNote('카메라를 찾을 수 없거나 권한이 차단되어 있습니다.');
    } finally {
      camBusyRef.current = false;
    }
  };

  const toggleScreenShare = async () => {
    setMediaNote(null);
    if (screenOn) {
      mediaGenRef.current += 1;
      getCallBridge()?.setLocalScreenStream(null);
      screenStreamRef.current?.getTracks().forEach((t) => t.stop());
      screenStreamRef.current = null;
      setScreenOn(false);
      return;
    }
    if (screenBusyRef.current) return;
    if (!navigator.mediaDevices?.getDisplayMedia) {
      setMediaNote('현재 기기(모바일 브라우저 등)에서는 화면 공유를 지원하지 않습니다.');
      return;
    }
    screenBusyRef.current = true;
    const gen = mediaGenRef.current;
    try {
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: true,
        audio: false,
      });
      if (mediaGenRef.current !== gen) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      screenStreamRef.current = stream;
      stream.getVideoTracks()[0]?.addEventListener('ended', () => {
        if (screenStreamRef.current === stream) {
          getCallBridge()?.setLocalScreenStream(null);
          screenStreamRef.current = null;
          setScreenOn(false);
        }
      });
      getCallBridge()?.setLocalScreenStream(stream);
      setScreenOn(true);
    } catch {
      setScreenOn(false);
      setMediaNote('화면 공유가 취소되었습니다.');
    } finally {
      screenBusyRef.current = false;
    }
  };

  const toggleHand = () => {
    setHandRaised((prev) => {
      const next = !prev;
      const bridge = getCallBridge();
      if (bridge) bridge.setHandRaised(next);
      else sendCallCmd('set-hand', next);
      return next;
    });
  };

  useEffect(() => {
    if (!audioPanelOpen) {
      stopMicTest();
      return;
    }
    setAudioPrefs(readAudioPrefs());
    void refreshMics();
  }, [audioPanelOpen, refreshMics, stopMicTest]);

  useEffect(() => () => stopAllMedia(), [stopAllMedia]);

  useEffect(() => {
    if (state.initialMode && meetingId === undefined) {
      setDraftMode(state.initialMode);
    }
  }, [state.initialMode, meetingId]);

  const meetings = useMeetings(state.projectId);
  const meetingDetail = useMeeting(meetingId);
  const { openMeeting } = useSettingsMutations(state.projectId);
  const consent = useConsent(meetingId, started ? 5000 : 3000);
  const tracks = useTracks(started ? meetingId : undefined, started ? 3000 : undefined);
  const mutations = useLobbyMutations(meetingId);

  const captureModeView = describeCaptureMode(meetingDetail.data?.capture_mode ?? draftMode);
  const isOfflineSingle = captureModeView.mode === 'single';
  const mine = consent.data?.roster.find((row) => row.user_id === userId);
  const otherRoster = (consent.data?.roster ?? []).filter((row) => row.user_id !== userId);
  const myTrack = tracks.data?.tracks.find((row) => row.user_id === userId);
  const chosen = meetings.data?.find((meeting) => meeting.meeting_id === meetingId);
  const title = meetingId === undefined ? '회의실 준비' : meetingLabel(chosen?.title, meetingId);
  const joinableMeetings = (meetings.data ?? []).filter((meeting) => meeting.status === 'pending');
  const canOpenStage = isOfflineSingle ? mine?.recording === true : Boolean(consent.data?.all_confirmed);
  const canOneClickJoin =
    !canOpenStage &&
    mine !== undefined &&
    mine.recording !== true &&
    (isOfflineSingle || otherRoster.every((member) => member.recording === true));

  const toggleAutoConsent = (enabled: boolean) => {
    setAutoConsent(enabled);
    writeAutoConsent(enabled);
  };

  useEffect(() => {
    if (
      !autoConsent ||
      started ||
      meetingId === undefined ||
      mine === undefined ||
      mine.recording !== null ||
      mutations.consent.isPending ||
      autoConsentedMeetingRef.current === meetingId
    ) {
      return;
    }
    autoConsentedMeetingRef.current = meetingId;
    const shouldEnter = isOfflineSingle || otherRoster.every((member) => member.recording === true);
    void (async () => {
      try {
        await mutations.consent.mutateAsync({ consent_type: 'recording', consented: true });
        if (shouldEnter) {
          if (isOfflineSingle) setTab('record');
          setStarted(true);
        }
      } catch (error) {
        setProblem(apiFailureText(error));
      }
    })();
  }, [autoConsent, started, meetingId, mine, isOfflineSingle, otherRoster, mutations.consent]);

  useEffect(() => {
    if (!state.minimized) titleRef.current?.focus();
  }, [state.minimized]);

  useEffect(() => {
    if (!started) return;
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      const fromCallFrame =
        callFrameRef.current?.contentWindow !== null &&
        callFrameRef.current?.contentWindow !== undefined &&
        event.source === callFrameRef.current.contentWindow;
      const fromRecordFrame =
        recordFrameRef.current?.contentWindow !== null &&
        recordFrameRef.current?.contentWindow !== undefined &&
        event.source === recordFrameRef.current.contentWindow;
      if (!fromCallFrame && !fromRecordFrame) return;
      const data = event.data as {
        type?: string;
        action?: string;
        meetingId?: number;
        micReady?: boolean;
        micMuted?: boolean;
        localSpeaking?: boolean;
        camOn?: boolean;
        screenOn?: boolean;
        handRaised?: boolean;
        summary?: string;
        peerCount?: number;
        streamVersion?: number;
        remotePeers?: RemotePeerState[];
      } | null;
      if (!data) return;
      if (data.type === 'teamflow-call-state') {
        if (!fromCallFrame) return;
        const bridge = getCallBridge();
        if (bridge) {
          if (camStreamRef.current && data.camOn === false) {
            bridge.setLocalCameraStream(camStreamRef.current);
          }
          if (screenStreamRef.current && data.screenOn === false) {
            bridge.setLocalScreenStream(screenStreamRef.current);
          }
        }
        setCallState((prev) => ({
          micReady: Boolean(data.micReady),
          micMuted: Boolean(data.micMuted),
          localSpeaking: Boolean(data.localSpeaking),
          summary:
            typeof data.summary === 'string' && data.summary
              ? data.summary
              : '통화 연결 확인 중…',
          peerCount: typeof data.peerCount === 'number' ? data.peerCount : 0,
          streamVersion:
            typeof data.streamVersion === 'number' ? data.streamVersion : prev.streamVersion,
          remotePeers: Array.isArray(data.remotePeers) ? data.remotePeers : prev.remotePeers,
        }));
        return;
      }
      if (data.type !== 'teamflow-call-action') return;
      if (data.action === 'open-record') {
        setTab('record');
        return;
      }
      if (data.action === 'leave' || data.action === 'go-lobby') {
        stopAllMedia();
        const rawTarget = data.meetingId ?? meetingId;
        const targetId =
          typeof rawTarget === 'number' && Number.isSafeInteger(rawTarget) && rawTarget > 0
            ? rawTarget
            : undefined;
        void queryClient.invalidateQueries({ queryKey: ['projects'] });
        void queryClient.invalidateQueries({ queryKey: ['meetings'] });
        publish(null);
        if (targetId !== undefined) {
          const dest = `/meeting/${targetId}/lobby`;
          if (onNavigate) onNavigate(dest);
          else window.location.assign(`/app${dest}`);
        }
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [started, meetingId, onNavigate, queryClient, stopAllMedia, getCallBridge]);

  // 회의가 바뀌면 이전 회의의 미디어·통화·자막 상태를 깨끗이 초기화합니다 (CAP-006).
  useEffect(() => {
    stopAllMedia();
    captionClientRef.current?.stop();
    captionClientRef.current = null;
    captionArchiveRef.current = [];
    setCaptionArchiveCount(0);
    setCaptionEntries([]);
    setCaptionsOn(false);
    setCaptionStatus('closed');
    setCaptionSlow(false);
    setHandRaised(false);
    setSelectedScreenId(null);
    setMediaNote(null);
    setAudioPanelOpen(false);
    setCallState({
      micReady: false,
      micMuted: false,
      localSpeaking: false,
      summary: '통화 연결을 준비하는 중입니다…',
      peerCount: 0,
      streamVersion: 0,
      remotePeers: [],
    });
  }, [meetingId, stopAllMedia]);

  const close = () => {
    const isRecording = started && myTrack?.status === 'recording';
    const confirmOpts = isRecording
      ? {
          title: '녹음 중 회의 창 닫기',
          message: '녹음이 진행 중입니다. 먼저 녹음 탭에서 종료해 주세요. 그래도 닫을까요?',
          confirmLabel: '닫기',
          tone: 'danger' as const,
        }
      : started
        ? {
            title: '회의 나가기',
            message: '진행 중인 회의에서 나갈까요? 작게 두기를 누르면 통화를 유지한 채 다른 화면을 볼 수 있습니다.',
            confirmLabel: '나가기',
            tone: 'primary' as const,
          }
        : null;
    if (confirmOpts !== null) {
      void confirmAction(confirmOpts).then((ok) => {
        if (!ok) return;
        stopAllMedia();
        publish(null);
        if (state.opener?.isConnected) state.opener.focus();
      });
      return;
    }
    stopAllMedia();
    publish(null);
    if (state.opener?.isConnected) state.opener.focus();
  };

  const chooseNew = async () => {
    setProblem(null);
    const resolvedTitle =
      draftTitle.trim() || (draftMode === 'single' ? '대면 회의' : '음성 회의');
    try {
      const created = await openMeeting.mutateAsync({
        title: resolvedTitle,
        captureMode: draftMode,
      });
      setDraftTitle('');
      setMeetingId(created.meeting_id);
      setTab(draftMode === 'single' ? 'record' : 'call');
    } catch (error) {
      setProblem(apiFailureText(error));
    }
  };

  const giveConsent = async (consent_type: string, consented: boolean) => {
    setProblem(null);
    try {
      await mutations.consent.mutateAsync({ consent_type, consented });
    } catch (error) {
      setProblem(apiFailureText(error));
    }
  };

  const oneClickJoin = async () => {
    if (joining || mutations.consent.isPending) return;
    setProblem(null);
    setJoining(true);
    try {
      await mutations.consent.mutateAsync({ consent_type: 'recording', consented: true });
      setTab(isOfflineSingle ? 'record' : 'call');
      setStarted(true);
    } catch (error) {
      setProblem(apiFailureText(error));
    } finally {
      setJoining(false);
    }
  };

  const trackBadge =
    myTrack?.status === 'recording'
      ? { text: '녹음 중', tone: 'dc-rec-pill', recording: true }
      : myTrack?.status === 'completed'
        ? { text: '녹음 완료', tone: 'dc-badge dc-badge--ok', recording: false }
        : { text: '녹음 전', tone: 'dc-badge', recording: false };

  const [elapsedSec, setElapsedSec] = useState(0);
  const recStartedMs = myTrack?.started_at ? Date.parse(myTrack.started_at) : NaN;
  useEffect(() => {
    if (!trackBadge.recording) {
      setElapsedSec(0);
      return;
    }
    const baseMs = Number.isFinite(recStartedMs) ? recStartedMs : Date.now();
    const update = () => {
      setElapsedSec(Math.max(0, Math.floor((Date.now() - baseMs) / 1000)));
    };
    update();
    const id = window.setInterval(update, 1000);
    return () => window.clearInterval(id);
  }, [trackBadge.recording, recStartedMs]);

  const elapsedClock = `${String(Math.floor(elapsedSec / 60)).padStart(2, '0')}:${String(elapsedSec % 60).padStart(2, '0')}`;

  // FE-016: 다른 프로젝트 전환 시 현재 녹음 진행 여부를 스토어에 보고한다.
  useEffect(() => {
    registerCallRecordingChecker(() => started && trackBadge.recording);
    return () => registerCallRecordingChecker(null);
  }, [started, trackBadge.recording]);

  // CAP-003: 마지막 갱신 시각 기준 최근 2건 롤링 오버레이 (다중 화자 starvation 해소 + 8초 페이드)
  const overlayCaptions = (() => {
    if (!captionsOn || captionDisplayMode === 'hidden') return [];
    const sorted = captionEntries
      .slice()
      .sort((a, b) => a.updatedAt - b.updatedAt)
      .filter((entry) => captionNowTick - entry.updatedAt <= 8000);
    return sorted.slice(-2);
  })();
  const latestFinalCaption = (() => {
    for (let i = captionEntries.length - 1; i >= 0; i -= 1) {
      if (captionEntries[i]?.isFinal) return captionEntries[i]!;
    }
    return null;
  })();
  const miniCaption = overlayCaptions[overlayCaptions.length - 1] ?? null;
  const captionStatusBadge =
    captionStatus === 'connected'
      ? { text: callState.micMuted ? '음소거 · 일시정지' : '실시간', tone: 'dc-badge dc-badge--ok' }
      : captionStatus === 'connecting' || captionStatus === 'reconnecting'
        ? { text: captionStatus === 'reconnecting' ? '재연결 중…' : '연결 중…', tone: 'dc-badge' }
        : captionStatus === 'error'
          ? { text: '연결 끊김', tone: 'dc-badge dc-badge--danger' }
          : { text: '꺼짐', tone: 'dc-badge' };

  return (
    <>
      {state.minimized && (
        <aside className="meeting-mini dc-pip dc-pip--room" aria-label="열려 있는 회의 창">
          <div className="dc-pip__row">
            <div className="dc-pip__hdr">
              <span className="dc-pip__live" title={title}>
                ● {title}
              </span>
              <span className={trackBadge.tone}>
                {trackBadge.recording ? `녹음 ${elapsedClock}` : trackBadge.text}
              </span>
            </div>
            <div className="dc-pip__actions">
              {started && (
                <button
                  type="button"
                  className={`btn btn--sm ${captionsOn ? 'btn--primary' : 'btn--ghost'}`}
                  aria-pressed={captionsOn}
                  onClick={() => setCaptionsOn((prev) => !prev)}
                  title={captionsOn ? '실시간 자막 끄기' : '실시간 자막 켜기'}
                >
                  자막
                </button>
              )}
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                aria-label="회의 창 다시 열기"
                onClick={() => publish({ ...state, minimized: false })}
              >
                다시 열기
              </button>
              <button
                type="button"
                className="dc-pip__btn dc-pip__btn--danger"
                onClick={close}
                aria-label="회의 창 닫기"
              >
                닫기
              </button>
            </div>
          </div>
          {started && captionsOn && miniCaption ? (
            <div className="dc-pip__caption" title={miniCaption.text}>
              <strong>{miniCaption.speakerName}:</strong>{' '}
              <span>
                {captionTargetLang !== 'none' && miniCaption.translations[captionTargetLang]
                  ? miniCaption.translations[captionTargetLang]
                  : miniCaption.text}
              </span>
            </div>
          ) : (
            <div className="dc-pip__sub-line">
              <div
                className={`dc-avatar dc-avatar--xs ${trackBadge.recording || callState.localSpeaking ? 'dc-avatar--speaking' : ''}`}
                aria-hidden="true"
              >
                {(userName || '나').slice(0, 1)}
              </div>
              <span className="dc-pip__sub">
                {started
                  ? callState.micMuted
                    ? '통화 중 · 음소거'
                    : callState.summary
                  : '입장 준비 중'}
              </span>
            </div>
          )}
        </aside>
      )}

      <Dialog.Root
        modal={false}
        open={!state.minimized}
        onOpenChange={(open) => {
          if (!open) close();
        }}
      >
        <Dialog.Portal forceMount>
          {!state.minimized && <div className="dc-call-backdrop" aria-hidden="true" />}
          <Dialog.Content
            forceMount
            className={`dc-call-shell dc-call-shell--portal${started ? '' : meetingId !== undefined ? ' dc-call-shell--prejoin' : ' dc-call-shell--compact'}`}
            hidden={state.minimized}
            onInteractOutside={(event) => event.preventDefault()}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              if (state.opener?.isConnected) state.opener.focus();
            }}
          >
            <header className="dc-call-top">
              <div className="dc-call-top__left">
                <Dialog.Title ref={titleRef} tabIndex={-1} className="dc-call-top__title">
                  {title}
                </Dialog.Title>
                {started && (
                  <span className={trackBadge.tone}>
                    {trackBadge.recording && <span className="dc-rec-dot" aria-hidden="true" />}
                    {trackBadge.text}
                  </span>
                )}
              </div>
              <div className="dc-call-top__actions">
                {started && autoConsent && (
                  <button
                    type="button"
                    className="dc-btn dc-btn--ghost"
                    onClick={() => toggleAutoConsent(false)}
                    title="다음 회의부터는 매번 직접 동의를 확인합니다"
                  >
                    자동 동의 해제
                  </button>
                )}
                {started && (
                  <button
                    type="button"
                    className="dc-btn dc-btn--ghost"
                    onClick={() => {
                      publish({ ...state, minimized: true });
                      requestAnimationFrame(() =>
                        document.querySelector<HTMLButtonElement>('.meeting-mini button')?.focus(),
                      );
                    }}
                  >
                    작게 두기
                  </button>
                )}
                <button
                  type="button"
                  className={`dc-btn ${started && trackBadge.recording ? 'dc-btn--danger' : 'dc-btn--ghost'}`}
                  onClick={close}
                >
                  닫기
                </button>
              </div>
            </header>

            <Dialog.Description className="visually-hidden">
              음성 통화와 녹음은 별도입니다. 동의 확인 후 회의를 시작할 수 있습니다.
            </Dialog.Description>

            {problem && (
              <div className="dc-problem dc-problem--stage">
                <Problem>{problem}</Problem>
              </div>
            )}

            {!started ? (
              <div className="dc-call-setup">
                {meetingId === undefined ? (
                  <div className="dc-setup-grid">
                    <div className="dc-setup-card">
                      <h2 className="dc-sec-title">새 회의</h2>
                      <form
                        onSubmit={(e) => {
                          e.preventDefault();
                          if (!openMeeting.isPending) void chooseNew();
                        }}
                      >
                        <div className="tf-mode-picker" role="radiogroup" aria-label="회의 녹음 방식">
                          {(
                            [
                              {
                                value: 'multitrack',
                                title: '온라인 통화',
                                desc: '각자 기기 · 화상·음성',
                              },
                              {
                                value: 'single',
                                title: '오프라인 대면',
                                desc: '기기 1대 · 발언자 자동 구분',
                              },
                            ] as const
                          ).map((opt) => (
                            <button
                              key={opt.value}
                              type="button"
                              role="radio"
                              aria-checked={draftMode === opt.value}
                              tabIndex={draftMode === opt.value ? 0 : -1}
                              className={`tf-mode-option${draftMode === opt.value ? ' is-selected' : ''}`}
                              onClick={() => setDraftMode(opt.value)}
                              onKeyDown={(e) => {
                                if (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'ArrowUp' || e.key === 'ArrowDown') {
                                  e.preventDefault();
                                  const next = draftMode === 'multitrack' ? 'single' : 'multitrack';
                                  setDraftMode(next);
                                  const group = e.currentTarget.parentElement;
                                  const targetBtn = group?.querySelectorAll<HTMLButtonElement>('[role="radio"]')[
                                    next === 'multitrack' ? 0 : 1
                                  ];
                                  targetBtn?.focus();
                                }
                              }}
                            >
                              <strong className="t13">{opt.title}</strong>
                              <span className="t12 muted">{opt.desc}</span>
                            </button>
                          ))}
                        </div>
                        <label htmlFor="call-meeting-title" className="visually-hidden">
                          새 회의 이름 (선택)
                        </label>
                        <input
                          id="call-meeting-title"
                          type="text"
                          className="dc-input dc-input--spaced"
                          value={draftTitle}
                          placeholder="회의 이름 (선택 · 비우면 자동 지정)"
                          onChange={(event) => setDraftTitle(event.target.value)}
                        />
                        <button
                          type="submit"
                          className="dc-btn dc-btn--green dc-btn--full"
                          disabled={openMeeting.isPending}
                        >
                          {openMeeting.isPending ? '여는 중…' : '새 회의 열기'}
                        </button>
                      </form>

                      {meetings.isPending && (
                        <p role="status" className="dc-r-sub dc-problem--spaced">
                          불러오는 중…
                        </p>
                      )}
                      {meetings.isError && (
                        <div className="dc-problem dc-problem--spaced">
                          <Problem>
                            회의를 불러오지 못했습니다.{' '}
                            <button
                              type="button"
                              className="dc-btn dc-btn--ghost"
                              onClick={() => void meetings.refetch()}
                            >
                              다시 시도
                            </button>
                          </Problem>
                        </div>
                      )}
                    </div>

                    <div className="dc-setup-card">
                      <div className="dc-label">대기 중인 회의</div>
                      <ul className="meeting-room__list">
                        {joinableMeetings.map((meeting) => {
                          const scheduledTag =
                            meeting.started_at === null
                              ? `예정 · ${describeMeetingWhen(meeting)}`
                              : '대기 중';
                          return (
                            <li key={meeting.meeting_id}>
                              <button
                                type="button"
                                className="dc-btn dc-btn--ghost dc-btn--room-item"
                                onClick={() => {
                                  setProblem(null);
                                  setMeetingId(meeting.meeting_id);
                                }}
                              >
                                <span>
                                  {meetingLabel(meeting.title, meeting.meeting_id)} · {scheduledTag}
                                </span>
                                <span aria-hidden="true">→</span>
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                      {joinableMeetings.length === 0 && (
                        <p className="dc-r-sub">대기 중인 회의가 없습니다.</p>
                      )}
                    </div>
                  </div>
                ) : (
                  <div className="dc-prejoin-compact">
                    <div className="dc-prejoin-compact__meta">
                      <span className="tf-mode-banner__badge">{captureModeView.badge}</span>
                      <span className="t12 muted">{captureModeView.title}</span>
                      <a
                        href={`/app/meeting/${meetingId}/lobby`}
                        className="dc-prejoin-compact__lobby"
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        대기실 <span aria-hidden="true">↗</span>
                      </a>
                    </div>

                    {consent.isError && (
                      <div className="dc-problem">
                        <Problem>
                          동의 현황을 불러오지 못했습니다.{' '}
                          <button
                            type="button"
                            className="dc-btn dc-btn--ghost"
                            onClick={() => void consent.refetch()}
                          >
                            다시 시도
                          </button>
                        </Problem>
                      </div>
                    )}
                    {consent.isPending && (
                      <p role="status" className="dc-r-sub">
                        참여자 확인 중…
                      </p>
                    )}

                    {(consent.data?.roster ?? []).length > 0 && (
                      <div className="tf-roster-pills" aria-label="참여자 동의 현황">
                        {(consent.data?.roster ?? []).map((member) => {
                          const badge = consentBadge(member.recording);
                          return (
                            <div key={member.user_id} className="tf-roster-pill">
                              <span className="dc-avatar dc-avatar--xs" aria-hidden="true">
                                {(member.name || '?').slice(0, 1)}
                              </span>
                              <span className="tf-roster-pill__name">
                                {member.name}
                                {member.user_id === userId ? ' (나)' : ''}
                              </span>
                              <span className={badge.tone}>{badge.text}</span>
                            </div>
                          );
                        })}
                      </div>
                    )}

                    {mine && (
                      <fieldset className="meeting-room__consents dc-consent-box dc-consent-box--compact">
                        <legend className="visually-hidden">내 동의</legend>
                        <label className="dc-consent-check">
                          <input
                            type="checkbox"
                            checked={mine.recording === true}
                            disabled={mutations.consent.isPending || joining}
                            onChange={(event) => void giveConsent('recording', event.target.checked)}
                          />
                          <span>회의 녹음과 텍스트 변환에 동의합니다</span>
                        </label>
                        <label className="dc-consent-check dc-consent-check--sub">
                          <input
                            type="checkbox"
                            checked={autoConsent}
                            onChange={(event) => toggleAutoConsent(event.target.checked)}
                          />
                          <span className="t12 muted">다음 회의부터 자동 동의</span>
                        </label>
                      </fieldset>
                    )}

                    <details className="tf-opt-details">
                      <summary>녹음 세부 옵션 · 방식 안내</summary>
                      <div className="tf-opt-details__body">
                        <p className="t12 muted" style={{ margin: '0 0 8px' }}>
                          {captureModeView.speakerNote}
                        </p>
                        {mine &&
                          EXTRA_CONSENTS.map((item) => {
                            const apiConsentType: Record<typeof item.key, string> = {
                              rawAudio: 'raw_audio_retention',
                            };
                            const checked =
                              item.key === 'rawAudio' ? mine.raw_audio_retention === true : false;
                            return (
                              <label
                                key={item.key}
                                className="dc-consent-check dc-consent-check--extra"
                              >
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  disabled={mutations.consent.isPending || joining}
                                  onChange={(event) =>
                                    void giveConsent(
                                      apiConsentType[item.key],
                                      event.target.checked,
                                    )
                                  }
                                />
                                <span className="dc-consent-copy">
                                  <span>{item.label}</span>
                                  <span className="dc-r-sub">{item.hint}</span>
                                </span>
                              </label>
                            );
                          })}
                      </div>
                    </details>

                    <p id="room-consent-help" role="status" className="dc-prejoin-status">
                      {canOpenStage
                        ? '준비 완료 — 바로 입장할 수 있습니다.'
                        : canOneClickJoin
                          ? '아래 버튼으로 동의 후 바로 입장합니다.'
                          : isOfflineSingle
                            ? '현장 안내 후 동의해 주세요.'
                            : (consent.data?.message ?? '팀원 동의를 기다리는 중입니다.')}
                    </p>

                    <PreMeetingBriefCard
                      projectId={state.projectId}
                      brief={preBrief.data}
                      compact
                      onNavigate={(to) => {
                        publish({ ...state, minimized: true });
                        onNavigate?.(to);
                      }}
                    />

                    <div className="dc-prejoin-actions">
                      {canOneClickJoin ? (
                        <button
                          type="button"
                          className="dc-btn dc-btn--green dc-btn--full-lg"
                          disabled={joining || mutations.consent.isPending}
                          aria-describedby="room-consent-help"
                          onClick={() => void oneClickJoin()}
                        >
                          {joining
                            ? '입장 중…'
                            : isOfflineSingle
                              ? '동의하고 바로 녹음 열기'
                              : '동의하고 바로 입장'}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="dc-btn dc-btn--green dc-btn--full-lg"
                          aria-disabled={!canOpenStage}
                          aria-describedby="room-consent-help"
                          onClick={() => {
                            if (!canOpenStage) {
                              setProblem(
                                isOfflineSingle
                                  ? '먼저 녹음 동의에 체크해 주세요'
                                  : '전원의 녹음 동의를 먼저 확인해 주세요',
                              );
                              return;
                            }
                            setProblem(null);
                            setTab(isOfflineSingle ? 'record' : 'call');
                            setStarted(true);
                          }}
                        >
                          {isOfflineSingle ? '대면 녹음 화면 열기' : '통화와 녹음 화면 열기'}
                        </button>
                      )}
                      <button
                        type="button"
                        className="dc-btn dc-btn--ghost dc-btn--full"
                        onClick={() => {
                          setProblem(null);
                          setMeetingId(undefined);
                        }}
                      >
                        다른 회의 선택
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="dc-call-stage-wrap">
                {(() => {
                  const stageTabs: readonly ('call' | 'record' | 'chat' | 'captions')[] =
                    isOfflineSingle
                      ? ['record', 'captions', 'chat']
                      : ['call', 'record', 'captions', 'chat'];
                  const activeStageTab = stageTabs.includes(tab) ? tab : stageTabs[0]!;
                  return (
                    <>
                      {/* A11Y-003: 확정 자막만 스크린리더로 낭독하는 전용 숨김 라이브 영역 */}
                      <div className="visually-hidden" aria-live="polite" aria-atomic="true">
                        {captionsOn && latestFinalCaption
                          ? `${latestFinalCaption.speakerName}: ${
                              captionTargetLang !== 'none' &&
                              latestFinalCaption.translations[captionTargetLang]
                                ? latestFinalCaption.translations[captionTargetLang]
                                : latestFinalCaption.text
                            }`
                          : ''}
                      </div>

                      <div className="dc-stage-tabs" role="tablist" aria-label="회의 도구">
                        {stageTabs.map((key, index, keys) => (
                          <button
                            key={key}
                            id={`room-tab-${key}`}
                            type="button"
                            role="tab"
                            className={`dc-btn ${activeStageTab === key ? 'dc-btn--blurple' : 'dc-btn--ghost'}`}
                            aria-selected={activeStageTab === key}
                            aria-controls={`room-panel-${key}`}
                            tabIndex={activeStageTab === key ? 0 : -1}
                            onClick={() => setTab(key)}
                            onKeyDown={(event) => {
                              if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
                              event.preventDefault();
                              const next =
                                event.key === 'Home'
                                  ? keys[0]!
                                  : event.key === 'End'
                                    ? keys[keys.length - 1]!
                                    : keys[(index + (event.key === 'ArrowRight' ? 1 : keys.length - 1)) % keys.length]!;
                              setTab(next);
                              document.getElementById(`room-tab-${next}`)?.focus();
                            }}
                          >
                            {key === 'call'
                              ? '음성 통화'
                              : key === 'record'
                                ? '녹음 시작·종료'
                                : key === 'captions'
                                  ? `실시간 자막${captionsOn && captionStatus === 'connected' ? ' ●' : ''}`
                                  : '프로젝트 채팅'}
                          </button>
                        ))}
                      </div>

                      {/* CAP-005 & A11Y-003: 모든 탭(통화·자막·녹음·채팅·대면)에서 공유되는 오류/안내 배너 */}
                      <div role="alert" aria-live="assertive">
                        {(mediaNote || captionSlow) && (
                          <div className="tf-stage-notice">
                            <span>
                              {mediaNote ?? '네트워크가 느려 실시간 자막 전송이 지연되고 있습니다.'}
                            </span>
                            <div className="tf-row-actions">
                              {captionsOn && captionStatus === 'error' && (
                                <button
                                  type="button"
                                  className="dc-btn dc-btn--blurple"
                                  onClick={() => {
                                    setMediaNote(null);
                                    captionClientRef.current?.reconnectNow();
                                  }}
                                >
                                  다시 연결
                                </button>
                              )}
                              {mediaNote && (
                                <button
                                  type="button"
                                  className="dc-btn dc-btn--ghost tf-stage-notice__close"
                                  onClick={() => setMediaNote(null)}
                                >
                                  닫기
                                </button>
                              )}
                            </div>
                          </div>
                        )}
                      </div>

                      {stageTabs.map((key) => (
                        <section
                          key={key}
                          id={`room-panel-${key}`}
                          role="tabpanel"
                          aria-labelledby={`room-tab-${key}`}
                          hidden={activeStageTab !== key}
                          className={`meeting-room__panel${key === 'chat' ? ' meeting-room__panel--chat' : ''}${key === 'call' ? ' meeting-room__panel--stage' : ''}`}
                        >
                    {key === 'chat' ? (
                      <ChatWorkspace
                        projectId={state.projectId}
                        embedded
                        onNavigate={(to) => {
                          publish({ ...state, minimized: true });
                          if (onNavigate) onNavigate(to);
                          else window.location.assign(`/app${to}`);
                        }}
                      />
                    ) : key === 'captions' ? (
                      <div className="caption-panel">
                        <div className="caption-toolbar">
                          <button
                            type="button"
                            className={`dc-btn ${
                              captionsOn && captionStatus === 'connected'
                                ? 'dc-btn--green'
                                : captionsOn && captionStatus === 'error'
                                  ? 'dc-btn--danger'
                                  : 'dc-btn--blurple'
                            }`}
                            aria-pressed={captionsOn}
                            onClick={() => setCaptionsOn((prev) => !prev)}
                          >
                            {!captionsOn
                              ? '실시간 자막 켜기'
                              : captionStatus === 'connecting' || captionStatus === 'reconnecting'
                                ? '자막 연결 중…'
                                : captionStatus === 'error'
                                  ? '실시간 자막 끄기'
                                  : '실시간 자막 끄기'}
                          </button>
                          <span className={captionStatusBadge.tone}>{captionStatusBadge.text}</span>
                          {captionsOn && captionStatus === 'error' && (
                            <button
                              type="button"
                              className="dc-btn dc-btn--blurple"
                              onClick={() => {
                                setMediaNote(null);
                                captionClientRef.current?.reconnectNow();
                              }}
                            >
                              다시 연결
                            </button>
                          )}
                          <label className="caption-select-wrap">
                            <span className="t12 muted">말하는 언어</span>
                            <select
                              className="input"
                              value={captionSourceLang}
                              onChange={(e) => setCaptionSourceLang(e.target.value)}
                            >
                              {CAPTION_SOURCE_LANGUAGES.map((opt) => (
                                <option key={opt.code} value={opt.code}>
                                  {opt.label}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="caption-select-wrap">
                            <span className="t12 muted">번역 자막</span>
                            <select
                              className="input"
                              value={captionTargetLang}
                              onChange={(e) => setCaptionTargetLang(e.target.value)}
                            >
                              {CAPTION_TARGET_LANGUAGES.map((opt) => (
                                <option key={opt.code} value={opt.code}>
                                  {opt.label}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="caption-select-wrap">
                            <span className="t12 muted">화면 표시</span>
                            <select
                              className="input"
                              value={captionDisplayMode}
                              onChange={(e) =>
                                setCaptionDisplayMode(
                                  e.target.value as 'both' | 'translated' | 'hidden',
                                )
                              }
                            >
                              <option value="both">원문 + 번역</option>
                              <option value="translated">번역만</option>
                              <option value="hidden">자막 상자 숨김</option>
                            </select>
                          </label>
                          <button
                            type="button"
                            className="dc-btn dc-btn--ghost"
                            disabled={captionEntries.length === 0}
                            onClick={() => {
                              captionArchiveRef.current = [];
                              setCaptionArchiveCount(0);
                              setCaptionEntries([]);
                            }}
                          >
                            기록 비우기
                          </button>
                          <button
                            type="button"
                            className="dc-btn dc-btn--ghost"
                            disabled={
                              captionArchiveCount === 0 && !captionEntries.some((c) => c.isFinal)
                            }
                            onClick={downloadCaptionsSrt}
                          >
                            자막 파일 저장
                          </button>
                        </div>
                        {captionArchiveCount > 200 && (
                          <p className="t12 muted" style={{ margin: '0 0 6px' }}>
                            화면에는 최근 200건만 표시하며, 자막 파일 저장 시 전체{' '}
                            <span className="num">{captionArchiveCount}</span>건이 모두 저장됩니다.
                          </p>
                        )}
                        <div
                          ref={captionLogRef}
                          className="caption-log"
                          role="log"
                          onScroll={(e) => {
                            const el = e.currentTarget;
                            captionPinnedRef.current =
                              el.scrollHeight - el.scrollTop - el.clientHeight < 36;
                          }}
                        >
                          {captionEntries.length === 0 ? (
                            <p className="t13 muted">
                              {captionsOn
                                ? callState.micMuted
                                  ? '마이크가 음소거되어 있습니다. 음소거를 해제하면 실시간 자막이 표시됩니다.'
                                  : '마이크로 말씀하시면 실시간 자막과 번역이 여기에 표시됩니다.'
                                : '상단 버튼으로 실시간 자막을 켜세요. 자막은 저장되지 않고 회의 중에만 표시됩니다.'}
                            </p>
                          ) : (
                            captionEntries.map((entry) => {
                              const trText =
                                captionTargetLang !== 'none'
                                  ? entry.translations[captionTargetLang]
                                  : undefined;
                              return (
                                <div
                                  key={`${entry.speakerId}-${entry.segmentId}`}
                                  className={`caption-log__row${entry.isFinal ? '' : ' is-partial'}`}
                                >
                                  <div className="caption-log__head">
                                    <strong>{entry.speakerName}</strong>
                                    <span className="t11 muted num">
                                      {entry.isFinal ? formatCaptionClock(entry.startMs) : '인식 중…'}
                                    </span>
                                  </div>
                                  {(captionDisplayMode !== 'translated' || !trText) && (
                                    <p className="caption-log__orig">{entry.text}</p>
                                  )}
                                  {trText && <p className="caption-log__trans">{trText}</p>}
                                </div>
                              );
                            })
                          )}
                        </div>
                      </div>
                    ) : key === 'record' ? (
                      <iframe
                        ref={recordFrameRef}
                        title="참여자별 음성 녹음"
                        src={`/index.html?meeting=${meetingId}&embedded=1`}
                        allow="microphone; autoplay"
                      />
                    ) : (
                      <div className="tf-stage-shell">
                        <div className="tf-stage-viewport">
                          {(() => {
                            const bridge = getCallBridge();
                            const screenSources: Array<{
                              id: 'me' | number;
                              label: string;
                              headerLabel: string;
                              stream: MediaStream;
                            }> = [];
                            for (const peer of callState.remotePeers) {
                              if (peer.hasScreen) {
                                const rs = bridge?.getRemoteScreenStream(peer.userId);
                                if (rs) {
                                  screenSources.push({
                                    id: peer.userId,
                                    label: `${peer.name} 화면`,
                                    headerLabel: `${peer.name} 님의 화면 공유 중`,
                                    stream: rs,
                                  });
                                }
                              }
                            }
                            if (screenOn && screenStreamRef.current) {
                              screenSources.push({
                                id: 'me',
                                label: '내 화면',
                                headerLabel: '화면 공유 중 (실시간 전송)',
                                stream: screenStreamRef.current,
                              });
                            }
                            const chosenScreen =
                              screenSources.find((s) => s.id === selectedScreenId) ??
                              screenSources[0] ??
                              null;
                            const activeScreenStream = chosenScreen?.stream ?? null;
                            const hasAnyScreen = Boolean(activeScreenStream);
                            const screenLabel = chosenScreen
                              ? chosenScreen.headerLabel
                              : isOfflineSingle
                                ? '대면 녹음'
                                : '화상·음성 회의';
                            const myMuteSuffix = !callState.micReady
                              ? ' · 마이크 꺼짐'
                              : callState.micMuted
                                ? ' · 음소거'
                                : '';
                            return (
                              <>
                                <div className="dc-spotlight tf-stage-spotlight">
                                  <div className="dc-spotlight__hdr">
                                    <div className="dc-badge-group">
                                      <span
                                        className={`dc-badge ${hasAnyScreen ? 'dc-badge--live' : 'dc-badge--ok'}`}
                                      >
                                        {screenLabel}
                                      </span>
                                      <span className="dc-badge">{callState.summary}</span>
                                      {screenSources.length >= 2 && (
                                        <div
                                          className="tf-screen-switcher"
                                          role="group"
                                          aria-label="공유 화면 선택"
                                        >
                                          {screenSources.map((src) => (
                                            <button
                                              key={String(src.id)}
                                              type="button"
                                              className={`dc-btn ${chosenScreen?.id === src.id ? 'dc-btn--blurple' : 'dc-btn--ghost'} tf-screen-switcher__btn`}
                                              aria-pressed={chosenScreen?.id === src.id}
                                              onClick={() => setSelectedScreenId(src.id)}
                                            >
                                              {src.label}
                                            </button>
                                          ))}
                                        </div>
                                      )}
                                    </div>
                                    {screenOn && (
                                      <button
                                        type="button"
                                        className="dc-btn dc-btn--danger"
                                        onClick={() => void toggleScreenShare()}
                                      >
                                        공유 중지
                                      </button>
                                    )}
                                  </div>

                                  {hasAnyScreen ? (
                                    <div className="tf-screen-box">
                                      <StreamVideo
                                        stream={activeScreenStream}
                                        muted
                                        version={callState.streamVersion}
                                        className="dc-video-el tf-video-screen"
                                      />
                                    </div>
                                  ) : (
                                    <div className="tf-stage-grid">
                                      <div
                                        className={`dc-cam-tile tf-stage-tile${callState.micReady && !callState.micMuted && callState.localSpeaking ? ' dc-cam-tile--speaking' : ''}`}
                                      >
                                        {(!callState.micReady || callState.micMuted) && (
                                          <span className="tf-tile-mute-badge" aria-label={callState.micMuted ? '음소거됨' : '마이크 꺼짐'}>
                                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" aria-hidden="true">
                                              <line x1="1" y1="1" x2="23" y2="23" />
                                              <path d="M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V4a3 3 0 0 0-5.94-.6" />
                                              <path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.11 1.23" />
                                            </svg>
                                            <span>{callState.micMuted ? '음소거' : '마이크 꺼짐'}</span>
                                          </span>
                                        )}
                                        {camOn && camStreamRef.current ? (
                                          <StreamVideo
                                            stream={camStreamRef.current}
                                            muted
                                            version={callState.streamVersion}
                                            className="dc-video-el tf-video-cam"
                                          />
                                        ) : (
                                          <div className="tf-stage-avatar-wrap">
                                            <div className="dc-avatar dc-avatar--lg">
                                              {(userName || '나').slice(0, 1)}
                                            </div>
                                            <span className="t12 muted">
                                              {trackBadge.recording
                                                ? `녹음 중 · ${elapsedClock}`
                                                : !callState.micReady
                                                  ? '마이크 권한 대기'
                                                  : callState.micMuted
                                                    ? '음소거됨'
                                                    : '음성 참여 중'}
                                            </span>
                                          </div>
                                        )}
                                        <span className="dc-cam-tag">
                                          {userName} (나)
                                          {handRaised ? ' · 손 듦' : ''}
                                          {myMuteSuffix}
                                        </span>
                                      </div>

                                      {otherRoster.map((member) => {
                                        const peerTrack = tracks.data?.tracks.find(
                                          (row) => row.user_id === member.user_id,
                                        );
                                        const remoteInfo = callState.remotePeers.find(
                                          (row) => row.userId === member.user_id,
                                        );
                                        const remoteCamStream = remoteInfo?.hasCamera
                                          ? (bridge?.getRemoteCameraStream(member.user_id) ?? null)
                                          : null;
                                        const peerMicOff =
                                          remoteInfo !== undefined && remoteInfo.micReady === false;
                                        const peerMuted = Boolean(remoteInfo?.micMuted);
                                        const peerMuteSuffix = peerMicOff
                                          ? ' · 마이크 꺼짐'
                                          : peerMuted
                                            ? ' · 음소거'
                                            : '';
                                        const peerSpeaking =
                                          remoteInfo?.state === 'connected' &&
                                          !peerMuted &&
                                          !peerMicOff &&
                                          Boolean(remoteInfo?.speaking);
                                        const peerState =
                                          peerTrack?.status === 'recording'
                                            ? '녹음 중'
                                            : peerTrack?.status === 'completed'
                                              ? '녹음 완료'
                                              : remoteInfo?.state === 'connected'
                                                ? peerMicOff
                                                  ? '통화 연결됨 · 마이크 꺼짐'
                                                  : peerMuted
                                                    ? '통화 연결됨 · 음소거'
                                                    : '실시간 통화 중'
                                                : remoteInfo?.state === 'connecting' ||
                                                    remoteInfo?.state === 'new'
                                                  ? '통화 연결 중…'
                                                  : remoteInfo?.state === 'disconnected'
                                                    ? '신호 불안정'
                                                    : remoteInfo?.state === 'failed'
                                                      ? '연결 실패'
                                                      : '통화 입장 전';
                                        return (
                                          <div
                                            key={member.user_id}
                                            className={`dc-cam-tile tf-stage-tile${peerSpeaking ? ' dc-cam-tile--speaking' : ''}`}
                                          >
                                            {remoteInfo !== undefined && (peerMicOff || peerMuted) && (
                                              <span
                                                className="tf-tile-mute-badge"
                                                aria-label={peerMuted ? `${member.name} 음소거됨` : `${member.name} 마이크 꺼짐`}
                                              >
                                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" aria-hidden="true">
                                                  <line x1="1" y1="1" x2="23" y2="23" />
                                                  <path d="M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V4a3 3 0 0 0-5.94-.6" />
                                                  <path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.11 1.23" />
                                                </svg>
                                                <span>{peerMuted ? '음소거' : '마이크 꺼짐'}</span>
                                              </span>
                                            )}
                                            {remoteCamStream ? (
                                              <StreamVideo
                                                stream={remoteCamStream}
                                                muted
                                                version={callState.streamVersion}
                                                className="dc-video-el tf-video-remote-cam"
                                              />
                                            ) : (
                                              <div className="tf-stage-avatar-wrap">
                                                <div className="dc-avatar dc-avatar--lg">
                                                  {(member.name || '?').slice(0, 1)}
                                                </div>
                                                <span className="t12 muted">{peerState}</span>
                                              </div>
                                            )}
                                            <span className="dc-cam-tag">
                                              {member.name}
                                              {remoteInfo?.handRaised ? ' · 손 듦' : ''}
                                              {peerMuteSuffix}
                                            </span>
                                          </div>
                                        );
                                      })}

                                      {otherRoster.length === 0 && (
                                        <div className="dc-cam-tile tf-stage-tile tf-stage-tile--empty">
                                          <svg
                                            width="26"
                                            height="26"
                                            viewBox="0 0 24 24"
                                            fill="none"
                                            stroke="currentColor"
                                            strokeWidth="1.8"
                                            aria-hidden="true"
                                          >
                                            <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" />
                                            <circle cx="9" cy="7" r="4" />
                                            <path d="M23 21v-2a4 4 0 0 0-3-3.87" />
                                            <path d="M16 3.13a4 4 0 0 1 0 7.75" />
                                          </svg>
                                          <span className="t12 muted">다른 팀원의 입장을 기다리는 중입니다</span>
                                        </div>
                                      )}
                                    </div>
                                  )}
                                </div>

                                {hasAnyScreen && (
                                  <div className="dc-cam-strip tf-cam-strip">
                                    <div
                                      className={`dc-cam-tile${callState.micReady && !callState.micMuted && callState.localSpeaking ? ' dc-cam-tile--speaking' : ''}`}
                                    >
                                      {camOn && camStreamRef.current ? (
                                        <StreamVideo
                                          stream={camStreamRef.current}
                                          muted
                                          version={callState.streamVersion}
                                          className="dc-video-el tf-video-cam"
                                        />
                                      ) : (
                                        <div className="dc-avatar dc-avatar--md">
                                          {(userName || '나').slice(0, 1)}
                                        </div>
                                      )}
                                      <span className="dc-cam-tag">
                                        {userName} (나){handRaised ? ' · 손 듦' : ''}
                                        {myMuteSuffix}
                                      </span>
                                    </div>
                                    {otherRoster.map((member) => {
                                      const remoteInfo = callState.remotePeers.find(
                                        (row) => row.userId === member.user_id,
                                      );
                                      const remoteCamStream = remoteInfo?.hasCamera
                                        ? (bridge?.getRemoteCameraStream(member.user_id) ?? null)
                                        : null;
                                      const peerMicOff =
                                        remoteInfo !== undefined && remoteInfo.micReady === false;
                                      const peerMuted = Boolean(remoteInfo?.micMuted);
                                      const peerMuteSuffix = peerMicOff
                                        ? ' · 마이크 꺼짐'
                                        : peerMuted
                                          ? ' · 음소거'
                                          : '';
                                      const peerSpeaking =
                                        remoteInfo?.state === 'connected' &&
                                        !peerMuted &&
                                        !peerMicOff &&
                                        Boolean(remoteInfo?.speaking);
                                      return (
                                        <div
                                          key={member.user_id}
                                          className={`dc-cam-tile${peerSpeaking ? ' dc-cam-tile--speaking' : ''}`}
                                        >
                                          {remoteCamStream ? (
                                            <StreamVideo
                                              stream={remoteCamStream}
                                              muted
                                              version={callState.streamVersion}
                                              className="dc-video-el tf-video-remote-cam"
                                            />
                                          ) : (
                                            <div className="dc-avatar dc-avatar--md">
                                              {(member.name || '?').slice(0, 1)}
                                            </div>
                                          )}
                                          <span className="dc-cam-tag">
                                            {member.name}
                                            {remoteInfo?.handRaised ? ' · 손 듦' : ''}
                                            {peerMuteSuffix}
                                          </span>
                                        </div>
                                      );
                                    })}
                                  </div>
                                )}
                              </>
                            );
                          })()}

                          {/* CAP-002 & CAP-003: 영상 영역 내부 하단 진짜 오버레이 (독 점프 0px, 롤링 2줄) */}
                          {overlayCaptions.length > 0 && (
                            <div className="caption-overlay" aria-label="실시간 자막">
                              {overlayCaptions.map((entry) => {
                                const trText =
                                  captionTargetLang !== 'none'
                                    ? entry.translations[captionTargetLang]
                                    : undefined;
                                return (
                                  <div
                                    key={`${entry.speakerId}-${entry.segmentId}`}
                                    className="caption-overlay__item"
                                  >
                                    <span className="caption-overlay__speaker">
                                      {entry.speakerName}
                                    </span>
                                    <div className="caption-overlay__lines">
                                      {(captionDisplayMode !== 'translated' || !trText) && (
                                        <p
                                          className={`caption-overlay__orig${entry.isFinal ? '' : ' is-partial'}`}
                                        >
                                          {entry.text}
                                        </p>
                                      )}
                                      {trText && <p className="caption-overlay__trans">{trText}</p>}
                                    </div>
                                  </div>
                                );
                              })}
                            </div>
                          )}
                        </div>

                        {audioPanelOpen && (
                          <div className="tf-audio-drawer" aria-label="마이크 및 오디오 설정">
                            <div className="tf-audio-drawer__head">
                              <strong className="t13">마이크 · 오디오 장치 설정</strong>
                              <div className="tf-audio-drawer__head-actions">
                                <button
                                  type="button"
                                  className="dc-btn dc-btn--ghost"
                                  onClick={() => void probeMicListWithPermission()}
                                >
                                  장치 다시 찾기
                                </button>
                                <button
                                  type="button"
                                  className="dc-btn dc-btn--ghost"
                                  onClick={() => setAudioPanelOpen(false)}
                                >
                                  접기
                                </button>
                              </div>
                            </div>

                            <div className="tf-audio-drawer__grid">
                              <label className="tf-audio-field">
                                <span className="t12 muted">입력 마이크</span>
                                <select
                                  className="dc-input"
                                  value={audioPrefs.inputDeviceId}
                                  onChange={(event) =>
                                    updateAudioPref('inputDeviceId', event.target.value)
                                  }
                                >
                                  <option value="default">시스템 기본 마이크</option>
                                  {mics.map((device, idx) => (
                                    <option key={device.deviceId} value={device.deviceId}>
                                      {device.label || `마이크 ${idx + 1}`}
                                    </option>
                                  ))}
                                </select>
                              </label>

                              <label className="tf-audio-field">
                                <span className="t12 muted">
                                  입력 감도 (<span className="num">{audioPrefs.micGain}%</span>)
                                </span>
                                <input
                                  type="range"
                                  min={50}
                                  max={150}
                                  step={5}
                                  value={audioPrefs.micGain}
                                  onChange={(event) =>
                                    updateAudioPref('micGain', Number(event.target.value))
                                  }
                                />
                              </label>

                              <div className="tf-audio-toggles">
                                <label className="dc-consent-check">
                                  <input
                                    type="checkbox"
                                    checked={audioPrefs.echoCancellation}
                                    onChange={(event) =>
                                      updateAudioPref('echoCancellation', event.target.checked)
                                    }
                                  />
                                  <span>울림(에코) 제거</span>
                                </label>
                                <label className="dc-consent-check">
                                  <input
                                    type="checkbox"
                                    checked={audioPrefs.noiseSuppression}
                                    onChange={(event) =>
                                      updateAudioPref('noiseSuppression', event.target.checked)
                                    }
                                  />
                                  <span>잡음 억제</span>
                                </label>
                              </div>

                              <div className="tf-audio-test">
                                <button
                                  type="button"
                                  className={`dc-btn ${testingMic ? 'dc-btn--danger' : 'dc-btn--blurple'}`}
                                  onClick={() => void toggleMicTest()}
                                >
                                  {testingMic ? '점검 중지' : '마이크 점검'}
                                </button>
                                <div className="tf-audio-meter" aria-hidden="true">
                                  <span
                                    style={{
                                      width: '100%',
                                      transformOrigin: 'left center',
                                      transform: `scaleX(${Math.max(0, Math.min(1, micLevel / 100))})`,
                                    }}
                                  />
                                </div>
                                <span className="t12 num muted">{micLevel}%</span>
                              </div>
                            </div>
                          </div>
                        )}

                        <div
                          className="dc-call-dock tf-call-dock"
                          role="toolbar"
                          aria-label="통화 미디어 제어"
                          onKeyDown={(e) => {
                            if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
                            const items = Array.from(
                              e.currentTarget.querySelectorAll<HTMLElement>('button, select'),
                            );
                            const idx = items.indexOf(document.activeElement as HTMLElement);
                            if (idx === -1) return;
                            e.preventDefault();
                            const next =
                              items[(idx + (e.key === 'ArrowRight' ? 1 : items.length - 1)) % items.length];
                            next?.focus();
                          }}
                        >
                          <button
                            type="button"
                            className={`dc-dock-btn ${
                              !callState.micReady
                                ? 'dc-dock-btn--locked'
                                : callState.micMuted
                                  ? 'dc-dock-btn--off'
                                  : 'dc-dock-btn--on'
                            }`}
                            aria-pressed={callState.micReady && !callState.micMuted}
                            onClick={() =>
                              sendCallCmd(callState.micReady ? 'toggle-mic' : 'retry-mic')
                            }
                          >
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                              <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z" />
                              <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
                              <line x1="12" y1="19" x2="12" y2="23" />
                              <line x1="8" y1="23" x2="16" y2="23" />
                            </svg>
                            <span>
                              {!callState.micReady
                                ? '마이크 허용'
                                : callState.micMuted
                                  ? '음소거됨'
                                  : '마이크 켜짐'}
                            </span>
                          </button>

                          <button
                            type="button"
                            className={`dc-dock-btn ${camOn ? 'dc-dock-btn--on' : ''}`}
                            aria-pressed={camOn}
                            onClick={() => void toggleCamera()}
                          >
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                              <polygon points="23 7 16 12 23 17 23 7" />
                              <rect x="1" y="5" width="15" height="14" rx="2" />
                            </svg>
                            <span>{camOn ? '카메라 끄기' : '카메라 켜기'}</span>
                          </button>

                          <button
                            type="button"
                            className={`dc-dock-btn ${screenOn ? 'dc-dock-btn--on' : ''}`}
                            aria-pressed={screenOn}
                            onClick={() => void toggleScreenShare()}
                          >
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                              <rect x="2" y="3" width="20" height="14" rx="2" />
                              <line x1="8" y1="21" x2="16" y2="21" />
                              <line x1="12" y1="17" x2="12" y2="21" />
                            </svg>
                            <span>{screenOn ? '공유 중지' : '화면 공유'}</span>
                          </button>

                          <button
                            type="button"
                            className={`dc-dock-btn ${handRaised ? 'dc-dock-btn--on' : ''}`}
                            aria-pressed={handRaised}
                            onClick={toggleHand}
                          >
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                              <path d="M18 11V6a2 2 0 0 0-4 0v4" />
                              <path d="M14 10V4a2 2 0 0 0-4 0v6" />
                              <path d="M10 10.5V6a2 2 0 0 0-4 0v8" />
                              <path d="M18 8a2 2 0 1 1 4 0v6a8 8 0 0 1-8 8h-2c-2.8 0-4.5-.86-5.99-2.34l-3.6-3.6a2 2 0 0 1 2.83-2.82L7 15" />
                            </svg>
                            <span>{handRaised ? '손내리기' : '손들기'}</span>
                          </button>

                          <button
                            type="button"
                            className={`dc-dock-btn ${audioPanelOpen ? 'dc-dock-btn--on' : ''}`}
                            aria-expanded={audioPanelOpen}
                            onClick={() => setAudioPanelOpen((prev) => !prev)}
                          >
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                              <line x1="4" y1="21" x2="4" y2="14" />
                              <line x1="4" y1="10" x2="4" y2="3" />
                              <line x1="12" y1="21" x2="12" y2="12" />
                              <line x1="12" y1="8" x2="12" y2="3" />
                              <line x1="20" y1="21" x2="20" y2="16" />
                              <line x1="20" y1="12" x2="20" y2="3" />
                              <line x1="1" y1="14" x2="7" y2="14" />
                              <line x1="9" y1="8" x2="15" y2="8" />
                              <line x1="17" y1="16" x2="23" y2="16" />
                            </svg>
                            <span>오디오 설정</span>
                          </button>

                          <button
                            type="button"
                            className={`dc-dock-btn ${
                              captionsOn && captionStatus === 'connected'
                                ? 'dc-dock-btn--on'
                                : captionsOn && captionStatus === 'error'
                                  ? 'dc-dock-btn--off'
                                  : ''
                            }`}
                            aria-pressed={captionsOn}
                            onClick={() => setCaptionsOn((prev) => !prev)}
                          >
                            <span>
                              {!captionsOn
                                ? '실시간 자막'
                                : captionStatus === 'connecting' || captionStatus === 'reconnecting'
                                  ? '자막 연결 중'
                                  : captionStatus === 'error'
                                    ? '자막 끊김'
                                    : '실시간 자막 켜짐'}
                            </span>
                          </button>

                          {captionsOn && (
                            <select
                              aria-label="실시간 번역 언어"
                              className="dc-dock-select"
                              value={captionTargetLang}
                              onChange={(e) => setCaptionTargetLang(e.target.value)}
                            >
                              {CAPTION_TARGET_LANGUAGES.map((opt) => (
                                <option key={opt.code} value={opt.code}>
                                  {opt.label}
                                </option>
                              ))}
                            </select>
                          )}

                          <button
                            type="button"
                            className={`dc-dock-btn ${trackBadge.recording ? 'dc-dock-btn--rec' : ''}`}
                            onClick={() => setTab('record')}
                          >
                            <span>{trackBadge.recording ? `녹음 중 ${elapsedClock}` : '녹음 탭'}</span>
                          </button>
                        </div>

                        <div className={`tf-call-engine${engineExpanded ? ' is-expanded' : ''}`}>
                          <div className="tf-call-engine__bar">
                            <span className="t12 muted">음성·화상 연결 상태</span>
                            <button
                              type="button"
                              className="dc-btn dc-btn--ghost tf-call-engine__toggle"
                              aria-expanded={engineExpanded}
                              onClick={() => setEngineExpanded((prev) => !prev)}
                            >
                              {engineExpanded ? '연결 상세 접기' : '연결 상세 펼치기'}
                            </button>
                          </div>
                          <iframe
                            ref={callFrameRef}
                            title="실제 음성 통화"
                            src={`/call.html?meeting=${meetingId}&embedded=1`}
                            allow="microphone; camera; display-capture; autoplay"
                            className="tf-call-engine__frame"
                            onLoad={() => {
                              const bridge = getCallBridge();
                              if (!bridge) return;
                              if (camStreamRef.current) {
                                bridge.setLocalCameraStream(camStreamRef.current);
                              }
                              if (screenStreamRef.current) {
                                bridge.setLocalScreenStream(screenStreamRef.current);
                              }
                              if (handRaised) {
                                bridge.setHandRaised(true);
                              }
                            }}
                          />
                        </div>
                      </div>
                    )}
                  </section>
                ))}
                    </>
                  );
                })()}
              </div>
            )}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  );
}
