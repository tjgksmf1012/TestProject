import * as Dialog from '@radix-ui/react-dialog';
import * as Select from '@radix-ui/react-select';
import { useQuery } from '@tanstack/react-query';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { appRailHref } from '@lib/nav/rail.ts';
import { describeLogoutFailure, logoutOutcome } from '@lib/auth/session.ts';
import {
  AUDIO_PREFS_KEY,
  defaultAudioPrefs,
  parseAudioPrefs,
  scaleMicLevel,
  type AudioPrefs,
} from '@lib/audio/prefs.ts';
import { api, apiFailureText, ApiError } from '../api/client.ts';
import {
  useAccountSecurityMutations,
  useDeleteVoiceprint,
  useLogout,
  useMe,
  useSettingsMutations,
  useVoiceprint,
} from '../api/hooks.ts';
import { readAutoConsent, writeAutoConsent } from '../lib/consentPrefs.ts';
import { Problem } from './Problem.tsx';
import { confirmAction } from './ConfirmDialog.tsx';

export interface SelectOption {
  value: string;
  label: string;
  sublabel?: string;
}

function loadAudioPrefs(): AudioPrefs {
  try {
    return parseAudioPrefs(window.localStorage.getItem(AUDIO_PREFS_KEY));
  } catch {
    return defaultAudioPrefs();
  }
}

function saveAudioPrefs(prefs: AudioPrefs): void {
  try {
    window.localStorage.setItem(AUDIO_PREFS_KEY, JSON.stringify(prefs));
  } catch {
    /* ignore storage quota failures */
  }
}

/** 원래 선택 API를 유지하며 키보드와 초점 처리는 Radix가 담당합니다. */
export function DiscordSelect({
  id,
  value,
  options,
  icon,
  onChange,
  compact = false,
  warn = false,
  disabled = false,
  ariaLabel,
  variant = 'surface',
}: {
  id?: string;
  value: string;
  options: SelectOption[];
  icon?: ReactNode;
  onChange: (value: string) => void;
  compact?: boolean;
  warn?: boolean;
  disabled?: boolean;
  ariaLabel?: string;
  variant?: 'surface' | 'dark';
}) {
  // 빈 문자열도 '전체 담당자'처럼 실제 선택지입니다. Radix의 미선택 값과 구분합니다.
  const encoded = (entry: string) => `option:${entry}`;
  const isDark = variant === 'dark';
  return (
    <Select.Root
      value={encoded(value)}
      disabled={disabled}
      onValueChange={(next) => onChange(next.slice(7))}
    >
      <Select.Trigger
        id={id}
        disabled={disabled}
        aria-label={ariaLabel}
        className={`${isDark ? 'dc-cselect__trigger' : 'input'} ${compact ? (isDark ? 'dc-cselect--compact' : 'input--compact') : ''}`}
        data-warn={warn || undefined}
      >
        {icon && <span className={isDark ? 'dc-cselect__icon' : undefined}>{icon}</span>}
        <span className={isDark ? 'dc-cselect__label' : undefined}>
          <Select.Value placeholder="선택하세요" />
        </span>
        <Select.Icon> ▾</Select.Icon>
      </Select.Trigger>
      <Select.Portal>
        <Select.Content
          className={`picker__content ${isDark ? 'picker__content--dark' : 'picker__content--surface'}`}
          position="popper"
        >
          <Select.Viewport>
            {options.map((option) => (
              <Select.Item
                key={option.value}
                value={encoded(option.value)}
                className={`${isDark ? 'dc-cselect__opt' : 'btn btn--ghost'} picker__opt`}
              >
                <div className={isDark ? 'dc-cselect__opt-text' : undefined}>
                  <Select.ItemText>{option.label}</Select.ItemText>
                  {option.sublabel && isDark && (
                    <span className="dc-cselect__opt-sub">{option.sublabel}</span>
                  )}
                </div>
                <Select.ItemIndicator> ✓</Select.ItemIndicator>
              </Select.Item>
            ))}
          </Select.Viewport>
        </Select.Content>
      </Select.Portal>
    </Select.Root>
  );
}

const SETTINGS_TABS = ['voice', 'account', 'display'] as const;

export function SettingsModal({
  open,
  initialTab = 'voice',
  projectId,
  returnFocusTo,
  onClose,
}: {
  open: boolean;
  initialTab?: 'voice' | 'account' | 'display';
  projectId?: number;
  returnFocusTo?: { current: HTMLElement | null };
  onClose: () => void;
}) {
  const { data: me } = useMe();
  const { updatePassword } = useAccountSecurityMutations();
  const { saveProfile } = useSettingsMutations(projectId);
  const logoutMutation = useLogout();
  const [tab, setTab] = useState<'voice' | 'account' | 'display'>(initialTab);
  const voiceprint = useVoiceprint(projectId, open && tab === 'voice');
  const deleteVoiceprint = useDeleteVoiceprint(projectId);
  const authProviders = useQuery({
    queryKey: ['auth-providers'],
    queryFn: () => api.get<{ google: boolean }>('/api/auth/providers'),
    enabled: open && tab === 'account',
    staleTime: Infinity,
    retry: false,
  });

  const [prefs, setPrefs] = useState<AudioPrefs>(() => loadAudioPrefs());
  const [autoConsent, setAutoConsent] = useState<boolean>(() => readAutoConsent());
  const micGainRef = useRef(prefs.micGain);
  micGainRef.current = prefs.micGain;
  const [name, setName] = useState('');
  const [editingPw, setEditingPw] = useState(false);
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [mics, setMics] = useState<MediaDeviceInfo[]>([]);
  const [speakers, setSpeakers] = useState<MediaDeviceInfo[]>([]);
  const [testing, setTesting] = useState(false);
  const [level, setLevel] = useState(0);
  const [theme, setTheme] = useState<'light' | 'dark'>(
    () => (document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light'),
  );

  const streamRef = useRef<MediaStream | null>(null);
  const contextRef = useRef<AudioContext | null>(null);
  const frameRef = useRef(0);
  const generationRef = useRef(0);
  const openerRef = useRef<HTMLElement | null>(null);

  const stopMicCheck = useCallback(() => {
    generationRef.current++;
    cancelAnimationFrame(frameRef.current);
    streamRef.current?.getTracks().forEach((track) => track.stop());
    streamRef.current = null;
    void contextRef.current?.close().catch(() => undefined);
    contextRef.current = null;
    setTesting(false);
    setLevel(0);
  }, []);

  const refreshDevices = useCallback(async () => {
    if (!navigator.mediaDevices?.enumerateDevices) return;
    try {
      const all = await navigator.mediaDevices.enumerateDevices();
      setMics(all.filter((d) => d.kind === 'audioinput' && d.deviceId !== ''));
      setSpeakers(all.filter((d) => d.kind === 'audiooutput' && d.deviceId !== ''));
    } catch {
      /* ignore device enumeration failures */
    }
  }, []);

  useEffect(() => {
    if (!open) {
      stopMicCheck();
      setCurrentPassword('');
      setNewPassword('');
      setEditingPw(false);
      return;
    }
    setTab(initialTab);
    setNote(null);
    setError(null);
    setPrefs(loadAudioPrefs());
    setAutoConsent(readAutoConsent());
    setTheme(document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light');
    void refreshDevices();
    const md = navigator.mediaDevices;
    md?.addEventListener?.('devicechange', refreshDevices);
    return () => {
      md?.removeEventListener?.('devicechange', refreshDevices);
      stopMicCheck();
    };
  }, [open, initialTab, refreshDevices, stopMicCheck]);

  useEffect(() => {
    if (open && me?.name !== undefined) {
      setName(me.name);
    }
  }, [open, me?.name]);

  useEffect(
    () => () => {
      generationRef.current++;
      cancelAnimationFrame(frameRef.current);
      streamRef.current?.getTracks().forEach((track) => track.stop());
      void contextRef.current?.close().catch(() => undefined);
    },
    [],
  );

  const updatePref = <K extends keyof AudioPrefs>(key: K, val: AudioPrefs[K]) => {
    setPrefs((prev) => {
      const next = { ...prev, [key]: val };
      saveAudioPrefs(next);
      return next;
    });
  };

  const probeDevicesWithPermission = async () => {
    setError(null);
    setNote(null);
    if (!navigator.mediaDevices?.getUserMedia) {
      setError('이 브라우저에서는 오디오 장치에 접근할 수 없습니다.');
      return;
    }
    try {
      const media = await navigator.mediaDevices.getUserMedia({ audio: true });
      media.getTracks().forEach((t) => t.stop());
      await refreshDevices();
      setNote('연결된 오디오 장치 목록을 새로 확인했습니다.');
    } catch {
      await refreshDevices();
      setError('마이크를 찾지 못했거나 브라우저 마이크 권한이 차단되어 있습니다.');
    }
  };

  const micOptions: SelectOption[] = [
    { value: 'default', label: '시스템 기본 마이크' },
    ...mics
      .filter((d) => d.deviceId !== 'default')
      .map((d, idx) => ({
        value: d.deviceId,
        label: d.label || `마이크 입력 장치 #${idx + 1}`,
      })),
  ];

  const selectedMicValue = micOptions.some((o) => o.value === prefs.inputDeviceId)
    ? prefs.inputDeviceId
    : 'default';

  const toggleMicCheck = async () => {
    if (testing) {
      stopMicCheck();
      return;
    }
    stopMicCheck();
    setError(null);
    setNote(null);
    const ticket = generationRef.current;
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error('unsupported');
      const audioConstraint: MediaTrackConstraints | boolean =
        selectedMicValue !== 'default'
          ? {
              deviceId: { ideal: selectedMicValue },
              echoCancellation: prefs.echoCancellation,
              noiseSuppression: prefs.noiseSuppression,
            }
          : {
              echoCancellation: prefs.echoCancellation,
              noiseSuppression: prefs.noiseSuppression,
            };
      const media = await navigator.mediaDevices.getUserMedia({ audio: audioConstraint });
      if (ticket !== generationRef.current) {
        media.getTracks().forEach((track) => track.stop());
        return;
      }
      streamRef.current = media;
      const audio = new AudioContext();
      contextRef.current = audio;
      await audio.resume();
      if (ticket !== generationRef.current) return;
      const analyser = audio.createAnalyser();
      analyser.fftSize = 512;
      audio.createMediaStreamSource(media).connect(analyser);
      const samples = new Float32Array(analyser.fftSize);
      const draw = () => {
        if (ticket !== generationRef.current) return;
        analyser.getFloatTimeDomainData(samples);
        setLevel(scaleMicLevel(samples, micGainRef.current));
        frameRef.current = requestAnimationFrame(draw);
      };
      setTesting(true);
      draw();
      await refreshDevices();
    } catch {
      if (ticket !== generationRef.current) return;
      stopMicCheck();
      setError('마이크를 열지 못했습니다. 장치 연결과 브라우저의 마이크 권한을 확인해 주세요.');
    }
  };

  const applyTheme = (next: 'light' | 'dark') => {
    document.documentElement.dataset.theme = next;
    const themeMeta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    if (themeMeta) {
      themeMeta.content = next === 'dark' ? '#111827' : '#ffffff';
    }
    setTheme(next);
    setError(null);
    try {
      window.localStorage.setItem('tf_theme', next);
      setNote(`${next === 'dark' ? '어두운' : '밝은'} 화면 테마로 전환했습니다.`);
    } catch {
      setError('이번 창에는 적용했지만 테마 설정을 브라우저에 저장하지 못했습니다.');
    }
  };

  const handleLogout = () => {
    setError(null);
    logoutMutation.mutate(undefined, {
      onSuccess: () => {
        window.location.href = '/app/login';
      },
      onError: (err) => {
        const status = err instanceof ApiError ? (err.status === 0 ? null : err.status) : null;
        if (logoutOutcome(status) === 'done') {
          window.location.href = '/app/login';
          return;
        }
        setError(describeLogoutFailure(status));
      },
    });
  };

  const activeBars = Math.round((level / 100) * 42);
  const tabTitle =
    tab === 'voice' ? '마이크 및 오디오' : tab === 'account' ? '계정 · 보안' : '화면 테마';

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="dc-overlay dc-overlay--portal" />
        <Dialog.Content
          className="dc-modal dc-modal--portal"
          onOpenAutoFocus={() => {
            openerRef.current =
              document.activeElement instanceof HTMLElement ? document.activeElement : null;
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            stopMicCheck();
            const target = returnFocusTo?.current?.isConnected
              ? returnFocusTo.current
              : openerRef.current?.isConnected
                ? openerRef.current
                : null;
            if (returnFocusTo) returnFocusTo.current = null;
            target?.focus();
          }}
        >
          <aside className="dc-sidebar">
            <div className="dc-user-card">
              {me?.avatar ? (
                <img src={me.avatar} alt="" className="dc-avatar dc-avatar--img" />
              ) : (
                <div className="dc-avatar">{(me?.name ?? '나').slice(0, 1)}</div>
              )}
              <div className="dc-user-meta">
                <div className="dc-user-name">{me?.name ?? '사용자'}</div>
                <div className="dc-user-sub">{me?.email ?? '로그인됨'}</div>
              </div>
            </div>

            <div className="dc-nav-group">환경 설정</div>
            <div role="tablist" aria-label="설정 종류" className="dc-tablist">
              {SETTINGS_TABS.map((key, index) => (
                <button
                  key={key}
                  id={`settings-tab-${key}`}
                  type="button"
                  role="tab"
                  aria-selected={tab === key}
                  aria-controls={`settings-panel-${key}`}
                  tabIndex={tab === key ? 0 : -1}
                  className={`dc-nav-btn ${tab === key ? 'dc-nav-btn--active' : ''}`}
                  onClick={() => {
                    stopMicCheck();
                    setTab(key);
                    setCurrentPassword('');
                    setNewPassword('');
                    setEditingPw(false);
                    setError(null);
                    setNote(null);
                  }}
                  onKeyDown={(event) => {
                    if (
                      !['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(
                        event.key,
                      )
                    ) {
                      return;
                    }
                    event.preventDefault();
                    stopMicCheck();
                    const step = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1 : 2;
                    const next =
                      event.key === 'Home'
                        ? SETTINGS_TABS[0]
                        : event.key === 'End'
                          ? SETTINGS_TABS[2]
                          : SETTINGS_TABS[(index + step) % 3]!;
                    setTab(next);
                    setCurrentPassword('');
                    setNewPassword('');
                    setEditingPw(false);
                    setError(null);
                    setNote(null);
                    document.getElementById(`settings-tab-${next}`)?.focus();
                  }}
                >
                  {key === 'voice' ? '마이크' : key === 'account' ? '계정' : '화면'}
                </button>
              ))}
            </div>

            {projectId !== undefined && (
              <>
                <div className="dc-nav-group">프로젝트</div>
                <Link
                  to={appRailHref('project', projectId)}
                  className="dc-nav-btn dc-btn--link"
                  onClick={onClose}
                >
                  프로젝트 상세 설정 →
                </Link>
              </>
            )}
          </aside>

          <div className="dc-main">
            <header className="dc-header">
              <div>
                <Dialog.Title className="dc-header-title">환경 설정</Dialog.Title>
                <Dialog.Description className="dc-header-sub">
                  {tab === 'voice'
                    ? '회의에 사용할 마이크 입력과 실시간 음량을 미리 확인합니다.'
                    : tab === 'account'
                      ? '로그인한 계정의 이름과 세션 상태를 확인합니다.'
                      : '밝은 화면과 어두운 화면 중 편한 테마를 선택합니다.'}
                </Dialog.Description>
              </div>
              <Dialog.Close asChild>
                <button type="button" className="dc-close-btn" aria-label="설정 닫기">
                  <svg className="dc-ic" viewBox="0 0 24 24" aria-hidden="true">
                    <line x1="18" y1="6" x2="6" y2="18" />
                    <line x1="6" y1="6" x2="18" y2="18" />
                  </svg>
                </button>
              </Dialog.Close>
            </header>

            <div className="dc-content">
              <div className="dc-problem-slot">
                <Problem>{error}</Problem>
              </div>
              {note && (
                <p role="status" className="dc-note-ok dc-note-ok--top">
                  {note}
                </p>
              )}
              <section
                id={`settings-panel-${tab}`}
                role="tabpanel"
                aria-labelledby={`settings-tab-${tab}`}
              >
                {tab === 'voice' && (
                  <>
                    <div className="dc-sec-head-row">
                      <h2 className="dc-sec-title dc-sec-title--flush">
                        마이크 점검
                      </h2>
                      <div className="dc-badge-group">
                        <span className={`dc-badge ${mics.length > 0 ? 'dc-badge--ok' : ''}`}>
                          {mics.length > 0 ? `마이크 ${mics.length}개` : '마이크 미확인'}
                        </span>
                        {speakers.length > 0 && (
                          <span className="dc-badge">스피커 {speakers.length}개</span>
                        )}
                      </div>
                    </div>

                    <p className="dc-r-sub dc-sub--lead">
                      점검 음성은 서버로 보내지 않습니다. 여기서 고른 장치·옵션은 이 브라우저의
                      로컬 점검에 쓰이며, 실제 회의 녹음은 음성 회의실 녹음 탭에서 확인합니다.
                    </p>

                    <div className="dc-grid-2">
                      <div>
                        <label className="dc-label" htmlFor="dc-mic-select">
                          점검할 마이크
                        </label>
                        <DiscordSelect
                          id="dc-mic-select"
                          ariaLabel="점검할 마이크"
                          variant="dark"
                          value={selectedMicValue}
                          options={micOptions}
                          warn={mics.length === 0}
                          onChange={(val) => {
                            stopMicCheck();
                            updatePref('inputDeviceId', val);
                          }}
                        />
                      </div>

                      <div>
                        <div className="dc-label">감지된 장치 새로고침</div>
                        <button
                          type="button"
                          className="dc-btn dc-btn--ghost dc-btn--full-md"
                          onClick={() => void probeDevicesWithPermission()}
                        >
                          장치 다시 확인
                        </button>
                      </div>
                    </div>

                    <div className="dc-mic-test">
                      <button
                        type="button"
                        className={`dc-btn ${testing ? 'dc-btn--green' : 'dc-btn--blurple'}`}
                        onClick={() => {
                          if (testing) stopMicCheck();
                          else void toggleMicCheck();
                        }}
                      >
                        {testing ? '마이크 점검 종료' : '마이크 점검 시작'}
                      </button>

                      <div className="dc-meter" aria-hidden="true">
                        {Array.from({ length: 42 }).map((_, idx) => (
                          <span
                            key={idx}
                            className={`dc-meter-bar ${testing && idx < activeBars ? 'dc-meter-bar--on' : ''}`}
                          />
                        ))}
                      </div>
                    </div>

                    {testing && (
                      <>
                        <p role="status" className="visually-hidden">
                          마이크 점검을 진행하고 있습니다.
                        </p>
                        <p className="dc-note-ok dc-note-ok--mic">
                          입력 음량 {level}%{' '}
                          <meter
                            min={0}
                            max={100}
                            value={level}
                            aria-label="입력 음량"
                            className="dc-meter-val"
                          />
                        </p>
                      </>
                    )}

                    <div className="dc-hr" />

                    <div className="dc-label">점검 오디오 옵션 (이 브라우저에 저장되는 로컬 설정)</div>
                    <div className="dc-toggle-row">
                      <div>
                        <div className="dc-r-title">브라우저 잡음 억제</div>
                        <div className="dc-r-sub">마이크 점검 시 주변 잡음을 줄입니다</div>
                      </div>
                      <button
                        type="button"
                        role="switch"
                        aria-label="브라우저 잡음 억제"
                        aria-checked={prefs.noiseSuppression}
                        className={`dc-switch ${prefs.noiseSuppression ? 'dc-switch--on' : ''}`}
                        onClick={() => {
                          stopMicCheck();
                          updatePref('noiseSuppression', !prefs.noiseSuppression);
                        }}
                      />
                    </div>
                    <div className="dc-toggle-row">
                      <div>
                        <div className="dc-r-title">브라우저 에코 억제</div>
                        <div className="dc-r-sub">스피커 소리가 마이크로 되돌아가는 울림을 줄입니다</div>
                      </div>
                      <button
                        type="button"
                        role="switch"
                        aria-label="브라우저 에코 억제"
                        aria-checked={prefs.echoCancellation}
                        className={`dc-switch ${prefs.echoCancellation ? 'dc-switch--on' : ''}`}
                        onClick={() => {
                          stopMicCheck();
                          updatePref('echoCancellation', !prefs.echoCancellation);
                        }}
                      />
                    </div>
                    <div className="dc-toggle-row">
                      <div>
                        <div className="dc-r-title">회의 녹음 자동 동의</div>
                        <div className="dc-r-sub">
                          켜면 회의실 입장 시 녹음·텍스트 변환 동의를 자동으로 제출합니다 (언제든 끌 수 있습니다)
                        </div>
                      </div>
                      <button
                        type="button"
                        role="switch"
                        aria-label="회의 녹음 자동 동의"
                        aria-checked={autoConsent}
                        className={`dc-switch ${autoConsent ? 'dc-switch--on' : ''}`}
                        onClick={() => {
                          const next = !autoConsent;
                          setAutoConsent(next);
                          writeAutoConsent(next);
                          setNote(
                            next
                              ? '다음 회의부터 녹음 동의를 자동으로 제출합니다.'
                              : '회의 녹음 자동 동의를 해제했습니다. 다음 회의부터 직접 확인합니다.',
                          );
                        }}
                      />
                    </div>

                    <div className="dc-hr" />

                    <div className="dc-voiceid-card">
                      <div className="dc-voiceid-hdr">
                        <div className="dc-voiceid-title">
                          <div>
                            <div className="dc-r-title">발언자 구분 방식</div>
                            <div className="dc-r-sub">
                              온라인 통화는 각자 기기 녹음으로 발언자가 자동 확정되며, 대면 회의는 개인 목소리 정보 저장 없이 목소리 흐름만으로 사람 1·사람 2…로 분류합니다.
                            </div>
                          </div>
                        </div>
                        <span className="dc-badge">목소리 정보 미수집</span>
                      </div>

                      {voiceprint.isError && (
                        <div className="dc-problem">
                          <Problem>이전 목소리 정보 저장 상태를 확인하지 못했습니다.</Problem>
                        </div>
                      )}

                      {voiceprint.data?.has_stored_data && (
                        <div className="dc-voiceid-foot">
                          <span className="dc-r-sub">
                            이 프로젝트에 예전에 저장된 목소리 특징 자료가 남아 있습니다.
                          </span>
                          <button
                            type="button"
                            className="dc-btn dc-btn--danger"
                            disabled={deleteVoiceprint.isPending}
                            onClick={async () => {
                              const ok = await confirmAction({
                                title: '이전 음성 데이터 삭제',
                                message: '이 프로젝트에 예전에 저장된 내 목소리 특징 자료만 삭제할까요?',
                                confirmLabel: '삭제',
                                tone: 'danger',
                              });
                              if (!ok) {
                                return;
                              }
                              setError(null);
                              setNote(null);
                              try {
                                await deleteVoiceprint.mutateAsync();
                                setNote('저장된 목소리 특징 자료를 삭제했습니다.');
                              } catch (value) {
                                setError(apiFailureText(value));
                              }
                            }}
                          >
                            이전에 저장한 내 목소리 정보 삭제
                          </button>
                        </div>
                      )}
                    </div>
                  </>
                )}

                {tab === 'account' && (
                  <>
                    <h2 className="dc-sec-title">계정 및 보안</h2>

                    <div className="dc-acct-row">
                      <div>
                        <div className="dc-r-title">이메일 계정</div>
                        <div className="dc-r-sub">{me?.email ?? '로그인 정보 없음'}</div>
                      </div>
                      <span className="dc-badge dc-badge--ok">인증 세션</span>
                    </div>

                    <form
                      className="dc-pw-box"
                      onSubmit={async (event) => {
                        event.preventDefault();
                        setError(null);
                        setNote(null);
                        const trimmed = name.trim();
                        if (!trimmed || trimmed.length > 80) {
                          setError('이름은 1~80자로 적어 주세요.');
                          return;
                        }
                        try {
                          await saveProfile.mutateAsync({ name: trimmed });
                          setNote('이름을 저장했습니다.');
                        } catch (value) {
                          setError(apiFailureText(value));
                        }
                      }}
                    >
                      <label className="dc-label" htmlFor="settings-profile-name">
                        표시 이름
                      </label>
                      <div className="dc-name-row">
                        <input
                          id="settings-profile-name"
                          className="dc-input"
                          value={name}
                          maxLength={80}
                          required
                          onChange={(event) => setName(event.target.value)}
                          autoComplete="name"
                        />
                        <button
                          type="submit"
                          className="dc-btn dc-btn--blurple"
                          disabled={saveProfile.isPending}
                        >
                          이름 저장
                        </button>
                      </div>
                    </form>

                    <div className="dc-acct-row">
                      <div>
                        <div className="dc-r-title">비밀번호 변경</div>
                        <div className="dc-r-sub">
                          이메일과 비밀번호로 가입한 계정에서 사용할 수 있습니다 (Google 전용 계정은
                          비밀번호가 없습니다).
                        </div>
                      </div>
                      <button
                        type="button"
                        className="dc-btn dc-btn--ghost"
                        onClick={() => {
                          setEditingPw((prev) => {
                            if (prev) {
                              setCurrentPassword('');
                              setNewPassword('');
                            }
                            return !prev;
                          });
                          setError(null);
                        }}
                      >
                        {editingPw ? '취소' : '수정'}
                      </button>
                    </div>

                    {editingPw && (
                      <form
                        className="dc-pw-box"
                        onSubmit={async (event) => {
                          event.preventDefault();
                          setError(null);
                          setNote(null);
                          if (newPassword.length < 8) {
                            setError('새 비밀번호는 8자 이상이어야 합니다.');
                            return;
                          }
                          try {
                            await updatePassword.mutateAsync({
                              current_password: currentPassword,
                              new_password: newPassword,
                            });
                            setCurrentPassword('');
                            setNewPassword('');
                            setEditingPw(false);
                            setNote('비밀번호를 변경했습니다.');
                          } catch (value) {
                            setError(apiFailureText(value));
                          }
                        }}
                      >
                        <label className="dc-label" htmlFor="settings-current-pw">
                          현재 비밀번호
                        </label>
                        <input
                          id="settings-current-pw"
                          type="password"
                          className="dc-input"
                          required
                          value={currentPassword}
                          onChange={(event) => setCurrentPassword(event.target.value)}
                          autoComplete="current-password"
                        />
                        <label className="dc-label" htmlFor="settings-new-pw">
                          새 비밀번호 (8자 이상)
                        </label>
                        <input
                          id="settings-new-pw"
                          type="password"
                          className="dc-input"
                          required
                          value={newPassword}
                          onChange={(event) => setNewPassword(event.target.value)}
                          autoComplete="new-password"
                        />
                        <div>
                          <button
                            type="submit"
                            className="dc-btn dc-btn--blurple"
                            disabled={updatePassword.isPending}
                          >
                            비밀번호 변경
                          </button>
                        </div>
                      </form>
                    )}

                    {authProviders.data?.google === true && (
                      <div className="dc-acct-row">
                        <div>
                          <div className="dc-r-title">소셜 로그인</div>
                          <div className="dc-r-sub">
                            Google 계정 로그인을 로그인 화면에서 바로 이용할 수 있습니다.
                          </div>
                        </div>
                      </div>
                    )}

                    <div className="dc-acct-row dc-acct-row--last">
                      <div>
                        <div className="dc-r-title">로그아웃</div>
                        <div className="dc-r-sub">현재 기기의 인증 세션을 종료합니다</div>
                      </div>
                      <button
                        type="button"
                        className="dc-btn dc-btn--danger"
                        disabled={logoutMutation.isPending}
                        onClick={handleLogout}
                      >
                        로그아웃
                      </button>
                    </div>
                  </>
                )}

                {tab === 'display' && (
                  <>
                    <h2 className="dc-sec-title">화면 테마</h2>
                    <p className="dc-r-sub dc-sub--lead">
                      상단 툴바의 테마 버튼과 설정이 같은 상태를 공유합니다.
                    </p>
                    <div className="dc-radio-list" role="radiogroup" aria-label="화면 테마 선택">
                      {(
                        [
                          {
                            key: 'light',
                            title: '밝은 화면',
                            sub: '명확한 문서 대비의 기본 라이트 모드입니다.',
                          },
                          {
                            key: 'dark',
                            title: '어두운 화면',
                            sub: '야간 작업에 맞춘 다크 슬레이트 모드입니다.',
                          },
                        ] as const
                      ).map((opt) => {
                        const checked = theme === opt.key;
                        return (
                          <button
                            key={opt.key}
                            id={`settings-theme-${opt.key}`}
                            type="button"
                            role="radio"
                            aria-checked={checked}
                            tabIndex={checked ? 0 : -1}
                            className={`dc-radio-card ${checked ? 'dc-radio-card--checked' : ''}`}
                            onClick={() => applyTheme(opt.key)}
                            onKeyDown={(event) => {
                              if (
                                ![
                                  'ArrowLeft',
                                  'ArrowRight',
                                  'ArrowUp',
                                  'ArrowDown',
                                  'Home',
                                  'End',
                                ].includes(event.key)
                              ) {
                                return;
                              }
                              event.preventDefault();
                              const next =
                                event.key === 'Home'
                                  ? 'light'
                                  : event.key === 'End'
                                    ? 'dark'
                                    : opt.key === 'light'
                                      ? 'dark'
                                      : 'light';
                              applyTheme(next);
                              document.getElementById(`settings-theme-${next}`)?.focus();
                            }}
                          >
                            <span className={`dc-radio-dot ${checked ? 'dc-radio-dot--on' : ''}`} />
                            <div className="dc-radio-body">
                              <div className="dc-r-title">{opt.title}</div>
                              <div className="dc-r-sub">{opt.sub}</div>
                            </div>
                          </button>
                        );
                      })}
                    </div>
                  </>
                )}
              </section>
            </div>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
