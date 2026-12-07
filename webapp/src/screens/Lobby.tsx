import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { TrackRibbon, type RibbonSegment } from '../components/TrackRibbon.tsx';
import { Disclosure } from '../components/Disclosure.tsx';
import { Why } from '../components/Why.tsx';
import { Conditions, describeConditions, type Condition } from '../components/Conditions.tsx';
import {
  useConsent,
  useLobbyMutations,
  useMe,
  useMeeting,
  useMeetingProgress,
  useDiscardMeeting,
  useMakeMinutes,
  usePreMeetingBrief,
  useReprocess,
  useTracks,
} from '../api/hooks.ts';
import {
  captureAlerts,
  describeCaptureMode,
  lobbyPhase,
  meetingTitleProblem,
  memberStatuses,
  roomStatus,
  savedExtraConsents,
  startBlockers,
  verdictView,
  whyConsentBlocked,
  type TrackHealth,
  REPROCESS_CONFIRM,
  consentAffordance,
  discardAffordance,
  DISCARD_CONFIRM,
  EXTRA_CONSENTS,
  DEFAULT_OPTIONAL_CONSENT,
} from '@lib/lobby/room.ts';
import { axisTicks, buildDiagram, describeGap, meetingWindow, type TrackInput } from '@lib/track/diagram.ts';
import {
  describeRecordingSafety,
  isRiskyForRecording,
  recordingSafety,
} from '@lib/platform/recording.ts';
import { Problem } from '../components/Problem.tsx';
import { confirmAction } from '../components/ConfirmDialog.tsx';
import { describeMeetingStatus } from '@lib/home/next.ts';
import { describeActionFailure, describeLoadFailure, isImeComposing } from '@lib/ui/load.ts';
import { appSecondaryHref } from '@lib/nav/links.ts';
import { meetingLabel } from '@lib/ui/naming.ts';
import { ApiError } from '../api/client.ts';

// 회의 로비 — 시그니처가 사는 곳 (지시서 기타-6 §로비).
//
// 참가한 사람에게는 트랙 리본 LG. ⚠️ **아직 참가 안 한 사람에게는 축을
// 그리지 않습니다** (v2 F3) — 예전에는 빈 상태에도 축과 눈금을 그렸고
// "여기에 곧 기록이 쌓인다" 는 뜻이라고 적어 두었지만, 셋 다 대기 중이면
// 빈 회색 막대 셋이 화면의 무게중심을 차지했습니다. 잴 게 없으면 안
// 그리고, 그 자리는 「시작 전 확인」 이 씁니다 (v2 F5).

const EMPTY_TICKS = ['0분', '7', '13', '20', '27', '33', '40분'];

export default function Lobby() {
  const params = useParams();
  const rawMeetingId = Number(params['meetingId']);
  const hasValidId = Number.isInteger(rawMeetingId) && rawMeetingId > 0;
  const meetingId = hasValidId ? rawMeetingId : 0;
  const [pollStatus, setPollStatus] = useState<string | undefined>(undefined);
  const shouldPollLive =
    pollStatus === undefined ||
    pollStatus === 'pending' ||
    pollStatus === 'queued' ||
    pollStatus === 'processing';
  const shouldPollProgress = pollStatus === 'queued' || pollStatus === 'processing';
  const shouldFetchProgress =
    pollStatus === 'queued' || pollStatus === 'processing' || pollStatus === 'failed';
  const meeting = useMeeting(meetingId, shouldPollLive ? 5000 : undefined);
  useEffect(() => {
    if (meeting.data?.status !== undefined && meeting.data.status !== pollStatus) {
      setPollStatus(meeting.data.status);
    }
  }, [meeting.data?.status, pollStatus]);
  const consent = useConsent(meetingId, shouldPollLive ? 5000 : undefined);
  const tracks = useTracks(meetingId, shouldPollLive ? 5000 : undefined);
  const brief = usePreMeetingBrief(meeting.data?.project_id);
  const { data: me } = useMe();
  const m = useLobbyMutations(meetingId);

  /* ⛔ 명단도 같습니다 (결함 255). 아직 안 온 동안 화면은 「참가자 상태
     0명」과 「아직 아무도 참가하지 않았습니다」를 **단언**했습니다 —
     아무것도 모르는 채로요. 세는 것과 말하는 것은 명단이 온 뒤에. */
  const rosterKnown = consent.data !== undefined;
  // 회의 이름 고치기 (결함 268). 판단(빈 글·길이)은 `@lib`.
  const [renaming, setRenaming] = useState(false);
  const [titleDraft, setTitleDraft] = useState('');
  /* ⛔ **이름 고치기의 여닫이가 초점을 통째로 잃었습니다** (결함 303).
     「이름 고치기」를 누르면 그 단추가 사라지고 입력칸이 그 자리에
     생기는데, 초점을 쥐고 있던 단추가 없어지므로 초점이 `body` 로
     떨어집니다. 「저장」·「취소」도 같습니다 — **여닫이 셋 다**.

     낭독기 사용자는 문서 맨 위로 떨어지고, 키보드 사용자는 자기가 어디
     있었는지 잃습니다. AGENTS.md 가 손으로 지은 대화상자의 증상으로
     적어 둔 그것입니다(결함 280 — 「닫으면 body 에 떨어집니다」).

     ⚠️ **여는 쪽만 고치면 안 됩니다** — 닫는 두 갈래도 같이 데려옵니다. */
  const titleBox = useRef<HTMLInputElement>(null);
  const renameBtn = useRef<HTMLButtonElement>(null);
  /** 방금 생긴 칸으로. 캐럿은 글 끝에 — 앞에 두면 고치려다 앞에 끼워 넣습니다. */
  const focusTitleBox = useCallback((): void => {
    const box = titleBox.current;
    if (box === null) return;
    box.focus();
    const end = box.value.length;
    box.setSelectionRange(end, end);
  }, []);
  const titleProblem = meetingTitleProblem(titleDraft);
  const roster = consent.data?.roster ?? [];
  /* ⛔ **`?? []` 가 「못 받음」을 「아무도 참가 안 함」으로 접었습니다**
     (결함 255). `/tracks` 를 500 으로 막고 이미 녹음이 끝난 회의를 열면
     커버리지 100·98·42% 인 세 사람이 나란히 「미참가」로 섰고, 화면
     어디에도 못 받았다는 말이 없었습니다. 아직 안 온 동안도 같습니다 —
     `null` 을 넘겨 「모른다」고 말하게 합니다. */
  const trackList: TrackHealth[] | null = tracks.data ? tracks.data.tracks : null;
  const statuses = memberStatuses(roster, trackList);
  /* ⚠️ **국면을 넘깁니다** (결함 436 · 441). 이 인자는 결함 309 가 「끝난
     회의에 「**아직** 아무도 참가하지 않았습니다」라고 하지 않기」 위해
     만든 것인데, **SPA 는 넘긴 적이 없습니다.** 기본값이 `true` 라 309 도
     436 도 이쪽에서는 아무 일도 안 하고 있었습니다 — 「한쪽 뿌리만」이
     **인자 하나**에서 난 것입니다. */
  const roomPhase = lobbyPhase(meeting.data?.status);
  const room = roomStatus(statuses, rosterKnown, roomPhase.canStart);
  const blockers = startBlockers(roster);

  // 끝난 트랙이 있으면 실제 시간축 위에 구멍까지 그립니다.
  const inputs: TrackInput[] = useMemo(
    () =>
      (trackList ?? []).map((t) => ({
        userId: t.user_id,
        startedAt: t.started_at ?? null,
        endedAt: t.ended_at ?? null,
        gaps: t.gaps ?? [],
      })),
    [trackList],
  );
  const diagram = useMemo(() => buildDiagram(inputs), [inputs]);
  const window_ = useMemo(() => meetingWindow(inputs), [inputs]);
  const ticks = diagram.durationMs > 0 ? axisTicks(diagram.durationMs) : EMPTY_TICKS;

  const segmentsFor = (userId: number): RibbonSegment[] => {
    if (window_ === null || diagram.durationMs === 0) return [];
    const input = inputs.find((i) => i.userId === userId);
    const startMs = input?.startedAt ? Date.parse(input.startedAt) : NaN;
    const endMs = input?.endedAt ? Date.parse(input.endedAt) : NaN;
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) return [];
    const total = diagram.durationMs;
    const left = (startMs - window_.startMs) / total;
    const right = (endMs - window_.startMs) / total;
    const segments: RibbonSegment[] = [{ start: left, end: right, kind: 'known' }];
    for (const span of diagram.gaps.get(userId) ?? []) {
      segments.push({ start: span.left / 100, end: (span.left + span.width) / 100, kind: 'unknown' });
    }
    return segments;
  };

  const mine = me !== null && me !== undefined ? roster.find((r) => r.user_id === me.user_id) : undefined;
  const saved = me !== null && me !== undefined ? savedExtraConsents(roster, me.user_id) : { rawAudio: null };
  const [rawAudio, setRawAudio] = useState<boolean | null>(null);
  const rawAudioValue = rawAudio ?? saved.rawAudio ?? DEFAULT_OPTIONAL_CONSENT;
  const iAgreed = mine !== undefined && mine.recording === true;
  const captureModeView = describeCaptureMode(meeting.data?.capture_mode);
  const isOfflineSingle = captureModeView.mode === 'single';

  // 녹음 화면으로 넘어가는 관문. 오프라인 단일 기기 녹음은 진행자 본인 동의(참석자 안내 확인)로 바로 시작할 수 있다.
  const startConditions: Condition[] = isOfflineSingle
    ? [{ label: '참석자 안내·본인 동의', met: iAgreed }]
    : [
        { label: '내 동의', met: iAgreed },
        { label: '전원 동의', met: blockers.length === 0 },
      ];
  // ⚠️ **이 화면은 오래도록 회의 상태를 안 봤습니다** (결함 214). 다섯
  //    상태에서 화면이 글자까지 같았고, 검토까지 끝난 회의에서도
  //    「녹음 화면으로」가 멀쩡히 눌렸습니다. 판단은 `@lib` 에 있습니다.
  /* ⚠️ **못 받았는데 「아직 아무도 참가하지 않았습니다」 라고 했습니다**
     (결함 224). 새로 가입한 사람이 남의 회의 주소를 열면 서버는 403 인데,
     화면은 참가자 0명짜리 빈 로비를 그렸습니다 — 「아무도 아직 안 들어온
     회의」 와 구별이 안 됩니다. 설정·기여도는 결함 211 에서 고쳤고,
     여기가 빠져 있었습니다. */
  const loadError = meeting.error ?? consent.error;
  const cannotLoad = !hasValidId
    ? describeLoadFailure('회의', 404)
    : loadError == null
      ? null
      : describeLoadFailure('회의', loadError instanceof ApiError ? loadError.status : null);
  const lobbyLoading = cannotLoad === null && (meeting.isPending || consent.isPending);

  // 위에서 이미 구했습니다 — 같은 판단을 두 번 부르지 않습니다.
  const phase = roomPhase;
  // 「다시 처리할 수 있는가」는 **서버가** 정합니다 (결함 231).
  // 대기·검토 완료 회의에서는 불필요한 /progress 폴링·조회를 생략합니다.
  const progress = useMeetingProgress(
    meetingId,
    shouldPollProgress ? 3000 : undefined,
    shouldFetchProgress,
  );
  const reprocess = useReprocess(meetingId);
  const discard = useDiscardMeeting(meetingId);
  const minutes = useMakeMinutes(meetingId, meeting.data?.project_id);
  const navigate = useNavigate();
  const canGoRecord = phase.canStart && startConditions.every((c) => c.met);

  // 지금 이 창이 녹음을 끝까지 붙잡을 수 있는가. 판단은 `@lib` 에 있습니다.
  const safety = recordingSafety(window, window.matchMedia('(display-mode: standalone)').matches);
  const risky = isRiskyForRecording(safety);
  // 한 명이라도 참가했으면 레인 칸을 유지합니다 — 참가한 사람과 아직인
  // 사람이 섞여 있을 때 축이 서로 어긋나면 시간을 견줄 수 없습니다.
  const anyJoined = statuses.some((s) => s.verdict !== 'not_joined');

  /** 동의 단추를 지금 못 누르는 까닭 (결함 239). 판단은 `@lib`. */
  /* ⚠️ **동의 칸이 국면을 안 봤습니다** (결함 310). 씨앗을 새로 심고
     회의 2(pending) 와 회의 5(failed·트랙 0개) 를 나란히 재니 동의 단추가
     `btn btn--primary` · rgb(61,58,174) · 「동의합니다」로 **글자까지**
     같았습니다 — 레거시도 같았습니다. 결함 251 의 결정(늦은 동의를
     서버가 막지 않는다)은 그대로 두고 **버튼이 무엇을 누르는 것인지**
     말하게 합니다. 판단은 `@lib`. */
  const consentAct = consentAffordance(phase.canStart, iAgreed);

  const consentBlocked = whyConsentBlocked({
    sending: m.consent.isPending,
    alreadyAgreed: iAgreed,
    refuseLabel: consentAct.refuseLabel,
  });

  const consentBusyRef = useRef(false);
  const submitConsent = async (consented: boolean) => {
    if (consentBusyRef.current) return;
    consentBusyRef.current = true;
    try {
      if (consented) {
        await m.consent.mutateAsync({ consent_type: 'raw_audio_retention', consented: rawAudioValue });
      }
      await m.consent.mutateAsync({ consent_type: 'recording', consented });
    } finally {
      consentBusyRef.current = false;
    }
  };

  /* ⚠️ 예전에는 `?? '회의 준비'` 였습니다 (결함 285) — **화면의 이름을
     회의의 이름 자리에** 쓴 것이고, 브라우저 탭까지 그 글자라 이름 없는
     회의를 둘 열면 탭 둘이 똑같았습니다. 이름은 `@lib` 한 벌. */
  const title = meetingLabel(meeting.data?.title, meeting.data?.id ?? meetingId);

  return (
    <AppShell
      title={title}
      projectId={meeting.data?.project_id}
      /* ⚠️ **머리줄이 아래 설명과 반대되는 말을 하고 있었습니다** (결함 214).
         실패한 회의에서 「아직 아무도 참가하지 않았습니다」 — 「아직」 은
         곧 들어온다는 뜻인데, 그 회의는 이미 끝났습니다. 방 상태는 녹음
         국면에서만 소식이고, 끝난 뒤에는 **회의가 어느 상태인가**가
         소식입니다. 낱말은 홈의 상태 칩과 같은 곳(`describeMeetingStatus`)
         에서 옵니다 — 두 화면이 갈라지지 않게. */
      meta={
        /* ⚠️ 못 받았으면 방 상태를 말하지 않습니다 (결함 224) — 「아직
           아무도 참가하지 않았습니다」 는 볼 권한이 없는 사람에게 거짓입니다. */
        cannotLoad !== null
          ? ''
          : lobbyLoading
            ? '회의 정보를 불러오는 중…'
            : phase.canStart
              ? room.message
              : describeMeetingStatus(meeting.data?.status ?? '')
      }
      actions={
        <div className="appbar__actions">
          {cannotLoad !== null || lobbyLoading ? null : (
          <>
          {/* ⚠️ **막았으면 갈 곳을 줍니다.** 예전에는 `needs_review` 만
              보고 「업무 후보 검토」를 그렸고, 검토가 끝난 회의(`confirmed`)
              에서는 나가는 문이 「통화 열기」뿐이었습니다. 어디로 보낼지는
              `lobbyPhase` 가 정합니다 — 화면은 그리기만 합니다. */}
          {phase.go !== null && (
            <Link
              className="btn btn--primary"
              to={
                phase.go.screen === 'review'
                  ? `/meeting/${meetingId}/review`
                  : `/project/${meeting.data?.project_id ?? ''}/kanban`
              }
            >
              {phase.go.label}
            </Link>
          )}
          {/* ⚠️ **실패해도 아무 말도 안 했습니다** (결함 218). 500 을 받아도
              화면 글자가 한 글자도 안 바뀌었고, 사람은 회의가 종료된 줄
              알고 떠납니다. 그 회의는 영영 처리되지 않습니다 — 강제 종료가
              있는 이유가 바로 그것을 푸는 것인데요. */}
          {m.finish.isError && (
            <Problem>
              {describeActionFailure(
                '회의 강제 종료',
                m.finish.error instanceof ApiError ? m.finish.error.status : null,
                m.finish.error instanceof ApiError ? m.finish.error.detail : null,
              )}
            </Problem>
          )}
          {room.needsForceFinish && (
            <button
              type="button"
              className="btn btn--secondary"
              disabled={m.finish.isPending}
              onClick={() => m.finish.mutate()}
            >
              회의 강제 종료
            </button>
          )}
          {!isOfflineSingle && (
            <a
              className={`btn btn--secondary${!canGoRecord ? ' btn--unmet btn--disabled-link' : ''}`}
              href={canGoRecord ? `/call.html?meeting=${meetingId}` : undefined}
              role={!canGoRecord ? 'link' : undefined}
              aria-disabled={!canGoRecord}
              tabIndex={0}
              aria-describedby={
                canGoRecord ? undefined : phase.canStart ? 'start-conds' : 'phase-note'
              }
              title={
                !canGoRecord
                  ? (phase.note ?? describeConditions(startConditions))
                  : undefined
              }
            >
              통화 열기
            </a>
          )}
          {/* 못 넘어가는 이유는 **버튼 옆에** 둡니다 (GOV.UK 권고). */}
          {phase.canStart && startConditions.some((c) => !c.met) && (
            <span className="conds-slot">
              <Conditions items={startConditions} id="start-conds" />
              {!isOfflineSingle && blockers.length > 0 && <Why about="녹음 시작 조건" lines={blockers} />}
            </span>
          )}
          <a
            className={`btn btn--primary${!canGoRecord ? ' btn--unmet btn--disabled-link' : ''}`}
            href={canGoRecord ? `/index.html?meeting=${meetingId}` : undefined}
            role={!canGoRecord ? 'link' : undefined}
            aria-disabled={!canGoRecord}
            tabIndex={0}
            aria-describedby={
              canGoRecord ? undefined : phase.canStart ? 'start-conds' : 'phase-note'
            }
            title={
              !canGoRecord
                ? (phase.note ?? describeConditions(startConditions))
                : undefined
            }
          >
            {isOfflineSingle ? '대면 녹음 시작하기' : '녹음 화면으로'}
          </a>
          </>
          )}
        </div>
      }
    >
      <div className="panes">
        {cannotLoad !== null ? (
          <section className="pane">
            <div className="pane__body">
              <div className="empty">
                <p style={{ margin: '0 0 var(--sp-4)' }}>{cannotLoad}</p>
                <Link className="btn btn--secondary btn--sm" to="/">
                  홈으로 돌아가기
                </Link>
              </div>
            </div>
          </section>
        ) : lobbyLoading ? (
          <section className="pane">
            <div className="pane__body">
              <div className="empty" role="status">
                회의 정보를 불러오는 중입니다…
              </div>
            </div>
          </section>
        ) : (
        <>
        <section className="pane" aria-label="참가자 상태">
          <div className="pane__head">
            <h2 className="pane__title">참가자 상태</h2>
            <span className="pane__count">{rosterKnown ? `${roster.length}명` : '—'}</span>
            {/* ⛔ **회의에 이름을 붙일 자리가 없었습니다** (결함 268).
                「회의 열기」는 제목을 안 묻고, 그래서 홈 목록에 「제목 없는
                회의」가 쌓입니다. 서버에는 길이 있었는데(이미 연 회의도
                제목만은 고칩니다) 부르는 화면이 0곳이었습니다.
                ⚠️ 「열 때 물어볼 것인가」는 사람이 정할 일이라 안 건드립니다
                — 여기서는 **언제든 되돌릴 수 있는 쪽**만 만듭니다. */}
            <span className="pane__hint">
              {renaming ? (
                <>
                  <input
                    className="input input--sm"
                    id="meeting-title-input"
                    ref={titleBox}
                    aria-label="회의 이름"
                    aria-invalid={titleProblem !== null}
                    aria-describedby="meeting-title-problem"
                    value={titleDraft}
                    onChange={(e) => setTitleDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (isImeComposing(e)) return;
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        if (m.rename.isPending || titleProblem !== null) return;
                        m.rename.mutate(titleDraft.trim(), {
                          onSuccess: () => {
                            setRenaming(false);
                            requestAnimationFrame(() => renameBtn.current?.focus());
                          },
                        });
                      } else if (e.key === 'Escape') {
                        e.preventDefault();
                        setRenaming(false);
                        requestAnimationFrame(() => renameBtn.current?.focus());
                      }
                    }}
                  />
                  <button
                    type="button"
                    className={`btn btn--secondary btn--sm${titleProblem !== null ? ' btn--unmet' : ''}`}
                    aria-disabled={titleProblem !== null}
                    aria-describedby={titleProblem !== null ? 'meeting-title-problem' : undefined}
                    onClick={() => {
                      if (m.rename.isPending) return;
                      if (titleProblem !== null) {
                        document.getElementById('meeting-title-input')?.focus();
                        return;
                      }
                      m.rename.mutate(titleDraft.trim(), {
                        onSuccess: () => {
                          setRenaming(false);
                          requestAnimationFrame(() => renameBtn.current?.focus());
                        },
                      });
                    }}
                  >
                    저장
                  </button>
                  <button
                    type="button"
                    className="btn btn--ghost btn--sm"
                    onClick={() => {
                      setRenaming(false);
                      requestAnimationFrame(() => renameBtn.current?.focus());
                    }}
                  >
                    취소
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  ref={renameBtn}
                  onClick={() => {
                    setTitleDraft(meeting.data?.title ?? '');
                    setRenaming(true);
                    /* 값이 붙은 다음에 옮겨야 캐럿이 글 끝에 섭니다. */
                    requestAnimationFrame(focusTitleBox);
                  }}
                >
                  이름 고치기
                </button>
              )}
            </span>
          </div>
          {/* ⚠️ `aria-describedby` 가 가리키는 자리는 **실제로 있어야**
              합니다 (결함 234). */}
          <Problem id="meeting-title-problem" tone="incomplete">
            {renaming ? titleProblem : null}
          </Problem>
          <Problem>{m.rename.isError ? describeActionFailure('회의 이름 고치기', m.rename.error instanceof ApiError ? m.rename.error.status : null, m.rename.error instanceof ApiError ? m.rename.error.detail : null) : null}</Problem>
          <div className="pane__body">
            {/* ⚠️ **홈이 한 말이 여기서 사라지고 있었습니다** (결함 214).
                홈은 "처리에 실패했습니다 — 트랙이 온전한지 확인하세요"
                라고 보내는데, 도착한 화면에는 「실패」라는 낱말이 **한 번도**
                안 나왔습니다. 대신 「시작 전 확인」과 「녹음 화면으로」가
                떠 있어, 이미 지나간 일을 준비하라고 말하고 있었습니다.

                `id` 는 막힌 「녹음 화면으로」가 `aria-describedby` 로
                가리킵니다 — 눈으로 보는 사람과 낭독기가 같은 문장을
                받습니다. */}
            {phase.note !== null && (
              <p className="phase-note" id="phase-note">
                {phase.note}
              </p>
            )}
            {(meeting.data?.status === 'queued' || meeting.data?.status === 'processing') &&
              progress.data && (
                <div className="notice" role="status" style={{ marginBottom: 'var(--sp-4)' }}>
                  <p style={{ margin: '0 0 6px' }}>
                    {progress.data.message || '회의를 처리하고 있습니다…'}
                    {progress.data.percent !== null && (
                      <strong className="num" style={{ marginLeft: '6px' }}>
                        {Math.round(progress.data.percent)}%
                      </strong>
                    )}
                  </p>
                  {progress.data.percent !== null && (
                    <progress
                      max={100}
                      value={Math.max(0, Math.min(100, progress.data.percent))}
                      style={{ width: '100%', height: '6px' }}
                    />
                  )}
                </div>
              )}
            {/* ⛔ **여기가 막다른 길이었습니다** (결함 231).
                화면은 「처리에 실패했습니다. 아래 트랙이 온전한지
                확인하세요」 라고 시켜 놓고, 확인한 사람에게 **누를 것을
                안 줬습니다.** 서버에는 `/reprocess` 가 있고 `progress` 가
                `can_reprocess: true` 라고 답하는데 SPA 로비는 그걸 한 번도
                안 물어봤습니다 — 레거시 로비(`lobby.html`)에는 있었고
                화면을 옮기면서 **버튼만 남겨졌습니다.**

                ⚠️ 언제 다시 처리할 수 있는지는 **서버가 정합니다.**
                화면이 `status` 로 스스로 정하면 규칙이 두 곳에 생깁니다. */}
            {progress.data?.can_reprocess === true && (
              <p className="phase-act">
                <button
                  type="button"
                  className="btn btn--secondary"
                  disabled={reprocess.isPending}
                  onClick={async () => {
                    // ⚠️ 되돌릴 수 없습니다 — 묻고 나서 합니다. 문구는
                    //    `@lib` 한 곳에 있습니다(레거시와 같은 말).
                    const ok = await confirmAction({
                      title: '회의 다시 처리',
                      message: REPROCESS_CONFIRM,
                      confirmLabel: '다시 처리',
                      tone: 'primary',
                    });
                    if (!ok) return;
                    reprocess.mutate();
                  }}
                >
                  {reprocess.isPending ? '다시 처리하는 중…' : '다시 처리하기'}
                </button>
                <Problem>
                  {reprocess.isError
                    ? describeActionFailure(
                        '다시 처리',
                        reprocess.error instanceof ApiError ? reprocess.error.status : null,
                        /* 409 는 「처리에 실패했거나 큐에 걸린 회의만 다시
                           처리할 수 있습니다」입니다 — 그 문장이 필요합니다. */
                        reprocess.error instanceof ApiError ? reprocess.error.detail : null,
                      )
                    : reprocess.isSuccess
                      ? (reprocess.data?.message ?? '')
                      : null}
                </Problem>
              </p>
            )}
            {/* ⛔ **눈금이 사람마다 한 벌씩 있었습니다** (결함 261). 셋이면
                같은 자(`0분 7 13 20 27 33 40분`)가 세 번 그려집니다 — 같은
                회의의 같은 시간축인데요. 값이 아니라 **잉크만** 세 배였고,
                이 화면에서 제일 반복되는 글자였습니다. 축은 위에 **한 벌**만
                두고, 줄에는 막대만 그립니다.
                ⚠️ 같은 격자(`.lrow`)를 써야 축과 막대가 어긋나지 않습니다. */}
            {anyJoined && (
              <div className="lrow lrow--axis" aria-hidden="true">
                <span />
                {/* ⚠️ 막대와 **같은 칸**(`.lrow__ribbon`)에 넣습니다 — 좁은
                    폭에서 칸이 접힐 때 축만 남으면 눈금이 어긋납니다. */}
                <div className="lrow__ribbon">
                  <div className="ribbon-axis">
                    {ticks.map((t) => (
                      <span key={t}>{t}</span>
                    ))}
                  </div>
                </div>
                <span />
              </div>
            )}
            {statuses.map((status) => {
              const track = trackList?.find((t) => t.user_id === status.userId);
              const gapSpans = diagram.gaps.get(status.userId) ?? [];
              // 모르는 것은 「참가했다」가 아닙니다 (결함 255).
              const joined = status.verdict !== 'not_joined' && status.verdict !== 'unknown';
              // 같은 판정이라도 **국면이 바뀌면 뜻이 달라집니다** — 끝난
              // 회의의 「대기」는 「미참가」입니다 (결함 214).
              const view = verdictView(status, phase.canStart);
              return (
                <div className={`lrow${anyJoined ? '' : ' lrow--nolane'}`} key={status.userId}>
                  <span className="lrow__name">{status.name}</span>
                  {/* ⚠️ **아직 참가 안 한 사람에게는 축을 그리지 않습니다**
                      (v2 F3). 셋 다 대기 중이면 빈 회색 막대가 셋 서 있었고,
                      레인이 "아는 것 / 모르는 것" 을 말하는 문법인데 잴 게
                      없을 때 막대를 그리면 그 문법이 무너집니다. 이 사람이
                      어떤 상태인지는 오른쪽 낱말이 말합니다. */}
                  <div className="lrow__ribbon">
                    {joined && (
                      <TrackRibbon
                        size="lg"
                        segments={segmentsFor(status.userId)}
                        label={`${status.name} — ${status.message}`}
                      />
                    )}
                  </div>
                  {/* 상태는 **한 낱말**, 문장은 `?` 안에.
                      예전에는 사람마다 같은 문장(`아직 참가하지 않았습니다`)이
                      그대로 붙어 셋이면 세 번 반복됐고, 끊긴 트랙의 진짜
                      경고가 그 반복 속에 묻혔습니다. */}
                  <span className="lrow__status">
                    <span className="lrow__word">{view.word}</span>
                    <Why
                      about={`${status.name} — 트랙 상태`}
                      lines={[
                        view.message,
                        ...gapSpans.map((span) => describeGap(span, diagram.durationMs)),
                        ...captureAlerts(track),
                      ]}
                    />
                  </span>
                </div>
              );
            })}
            {roster.length === 0 && consent.isSuccess && (
              <div className="empty">이 프로젝트에 팀원이 없습니다.</div>
            )}
            {/* ⚠️ "아직 아무도 참가하지 않았습니다" 를 여기 또 적지 않습니다 —
                헤더 meta 가 `room.message` 로 **같은 문장을 글자까지 똑같이**
                말하고 있었습니다. 동의 사유도 여기 있었지만, 그 사유가 막는
                것은 헤더의 버튼이므로 사유도 버튼 옆으로 옮겼습니다. */}

            {/* 시작 전 확인 (v2 F5) — F3 로 빈 막대를 걷어내고 남은 자리.
                채우려고 만든 글이 아닙니다: 이 제품에서 **녹음이 한 번
                끊기면 그 구간은 영영 못 잽니다.** 브라우저 탭은 창을 내리면
                녹음을 끊고, 그래서 이 저장소에 데스크톱 셸이 있습니다
                (docs/21). 그 사실을 확인할 자리가 여기 말고 없었습니다.
                두 줄 다 **이미 있는 판단**에서 옵니다 — 새 문구가 아닙니다. */}
            {phase.canStart && brief.data && brief.data.bullets.length > 0 && (
              <details className="ai-brief-card" open>
                <summary className="ai-brief-card__summary">
                  <span className="ai-brief-card__badge">30초 브리핑</span>
                  <strong>{brief.data.headline}</strong>
                </summary>
                <ul className="ai-brief-card__list">
                  {brief.data.bullets.map((b, idx) => (
                    <li key={`${b.category}-${idx}`} className="ai-brief-card__item">
                      <span className="ai-brief-card__label">{b.label}</span>
                      <span className="ai-brief-card__detail">{b.detail}</span>
                    </li>
                  ))}
                </ul>
              </details>
            )}

            {phase.canStart && room.recording === 0 && roster.length > 0 && (
              <div className="preflight">
                <h3 className="preflight__title">시작 전 확인</h3>
                <ul className="preflight__list">
                  {isOfflineSingle ? (
                    <li className={`preflight__item${iAgreed ? ' preflight__item--met' : ''}`}>
                      <span aria-hidden="true">{iAgreed ? '●' : '○'}</span>
                      <span className="preflight__label">참석자 안내·본인 동의</span>
                      {!iAgreed && (
                        <Why
                          about="오프라인 1기기 녹음 동의"
                          lines={['현장 참석자에게 녹음을 안내한 뒤 오른쪽에서 동의해 주세요.']}
                        />
                      )}
                    </li>
                  ) : (
                    <li className={`preflight__item${blockers.length === 0 ? ' preflight__item--met' : ''}`}>
                      <span aria-hidden="true">{blockers.length === 0 ? '●' : '○'}</span>
                      <span className="preflight__label">전원 동의</span>
                      {blockers.length > 0 && <Why about="아직 동의하지 않은 사람" lines={blockers} />}
                    </li>
                  )}
                  <li className={`preflight__item${risky ? '' : ' preflight__item--met'}`}>
                    <span aria-hidden="true">{risky ? '○' : '●'}</span>
                    <span className="preflight__label">녹음이 안 끊기는 환경</span>
                    <Why about="지금 이 창" lines={[describeRecordingSafety(safety)]} />
                  </li>
                </ul>
              </div>
            )}
            {/* ⭐ **회의 단위 동작은 맨 아래 한 줄로.** 처음에는 이 둘을
                참가자 명단 **위**에 뒀는데, 렌더해서 보니 화면을 열자마자
                제일 먼저 보이는 것이 「이 회의 무르기」였습니다 — 되돌릴 수
                없는 것에 맨 윗자리를 준 것입니다. 레거시 로비는 같은 동작을
                **맨 아래 줄**에 둡니다(칸반 보기 · 기여도 보기 · 회의록
                만들기 · 이 회의 무르기). 두 화면을 같은 순서로 둡니다.
                ⚠️ 코드만 보고는 안 보였습니다 — 캡처를 보고 잡았습니다. */}
            <div className="pane-acts">
              {/* ⛔ **여기도 레거시에만 있었습니다** (결함 306 → 321).
                  306 은 「회의록 만들기」를 부르는 곳이 **0곳**인데 보고서
                  화면이 「회의 로비에서 회의록을 만드세요」라고 말하던 것을
                  잡았습니다 — 그런데 그때 고친 것은 **레거시 로비뿐**이라
                  `/app` 으로 들어온 사람에게는 여전히 갈 곳이 없었습니다.

                  ⚠️ **만들고 나면 볼 자리로 데려갑니다.** SPA 보고서 화면이
                  생겼으므로 `/project/:id/reports?report=...` 로 이동합니다.
                  안 데려가면 만들어 놓고 어디 있는지 안 알려 주는 실패 ③ 입니다. */}
              {(() => {
                const st = meeting.data?.status;
                const canMakeMinutes = st === 'needs_review' || st === 'confirmed';
                if (!canMakeMinutes) return null;
                return (
                  <p className="phase-act">
                    <button
                      type="button"
                      className="btn btn--secondary"
                      disabled={minutes.isPending}
                      onClick={() => {
                        minutes.mutate(undefined, {
                          onSuccess: (created) => {
                            const project = meeting.data?.project_id;
                            if (project !== undefined) {
                              navigate(`${appSecondaryHref('reports', project)}?report=${created.id}`);
                            }
                          },
                        });
                      }}
                    >
                      {minutes.isPending ? '회의록을 만드는 중…' : '회의록 만들기'}
                    </button>
                    <Problem>
                      {minutes.isError
                        ? describeActionFailure(
                            '회의록 만들기',
                            minutes.error instanceof ApiError ? minutes.error.status : null,
                            minutes.error instanceof ApiError ? minutes.error.detail : null,
                          )
                        : null}
                    </Problem>
                  </p>
                );
              })()}
              {discardAffordance(meeting.data?.status ?? '', trackList?.length ?? 0).can && (
                <p className="phase-act">
                  <button
                    type="button"
                    className="btn btn--danger-quiet"
                    disabled={discard.isPending}
                    onClick={async () => {
                      const ok = await confirmAction({
                        title: '회의 취소',
                        message: DISCARD_CONFIRM,
                        confirmLabel: '회의 취소',
                        tone: 'danger',
                      });
                      if (!ok) return;
                      const project = meeting.data?.project_id;
                      discard.mutate(undefined, {
                        onSuccess: () => navigate(project !== undefined ? `/?project=${project}` : '/'),
                      });
                    }}
                  >
                    {discard.isPending ? '취소하는 중…' : '이 회의 취소'}
                  </button>
                  <Problem>
                    {discard.isError
                      ? describeActionFailure(
                          '회의 취소',
                          discard.error instanceof ApiError ? discard.error.status : null,
                          /* 409 는 「녹음이 N건 담긴 회의는…」입니다 — 서버가
                             사람에게 쓴 문장이 일반론보다 낫습니다(결함 300). */
                          discard.error instanceof ApiError ? discard.error.detail : null,
                        )
                      : null}
                  </Problem>
                </p>
              )}
            </div>
          </div>
        </section>

        <section className="pane" style={{ flex: '0 1 24rem' }} aria-label="녹음 동의">
          <div className="pane__head">
            <h2 className="pane__title">녹음 동의</h2>
          </div>
          <div className="pane__body">
            <div className="tf-mode-inline" style={{ marginBottom: 'var(--sp-3)' }}>
              <span className="tf-mode-banner__badge">{captureModeView.badge}</span>
              <span className="t12 muted">{captureModeView.title}</span>
            </div>
            <p className="t13" style={{ marginBottom: 'var(--sp-4)' }}>
              {isOfflineSingle
                ? '현장 참석자에게 녹음을 안내한 뒤 동의해 주세요.'
                : (consent.data?.message ?? '')}
            </p>
            {EXTRA_CONSENTS.map((item, i) => (
              <label
                key={item.key}
                className="t13"
                style={{
                  display: 'flex',
                  gap: 'var(--sp-3)',
                  marginBottom: i === EXTRA_CONSENTS.length - 1 ? 'var(--sp-4)' : 'var(--sp-3)',
                }}
              >
                <input
                  type="checkbox"
                  checked={rawAudioValue}
                  disabled={m.consent.isPending}
                  onChange={(e) => {
                    const prev = rawAudio;
                    const next = e.target.checked;
                    setRawAudio(next);
                    // 이미 녹음 동의한 상태에서도 원본 보관 선택은 즉시 반영한다.
                    if (iAgreed) {
                      m.consent.mutate(
                        { consent_type: 'raw_audio_retention', consented: next },
                        { onError: () => setRawAudio(prev) },
                      );
                    }
                  }}
                />
                <span style={{ display: 'grid', gap: '2px' }}>
                  {item.label}
                  <span className="t12 muted">{item.hint}</span>
                </span>
              </label>
            ))}
            <div className="sec__row">
              {/* ⚠️ `disabled` 가 아니라 `aria-disabled` 입니다 (결함 234).
                  이미 동의한 사람의 버튼이 `disabled` 면 **Tab 이 건너뛰어**
                  「동의했습니다」라는 그 말 자체에 닿지 못합니다. 눌러도
                  다시 안 보냅니다.
                  ⛔ 그런데 **왜 막혔는지는 말하지 않았습니다** (결함 239) —
                  `aria-describedby` 가 없었습니다. 동의 한 번은 요청 셋이라
                  느린 연결에서는 십수 초 동안 눌러도 안 먹는데 화면이 조용
                  했습니다. 판단은 `@lib` 의 `whyConsentBlocked`. */}
              <button
                type="button"
                className={`btn btn--${consentAct.primary ? 'primary' : 'secondary'}${consentBlocked !== null ? ' btn--unmet' : ''}`}
                aria-disabled={consentBlocked !== null}
                aria-describedby={consentBlocked !== null ? 'consent-why' : undefined}
                onClick={() => {
                  if (consentBlocked !== null) return;
                  void submitConsent(true).catch(() => undefined);
                }}
              >
                {consentAct.label}
              </button>
              {/* 되돌리는 쪽도 보내는 동안은 막힙니다 — 같은 사유를 가리킵니다. */}
              <button
                type="button"
                className={`btn btn--ghost${m.consent.isPending ? ' btn--unmet' : ''}`}
                aria-disabled={m.consent.isPending}
                aria-describedby={m.consent.isPending ? 'consent-why' : undefined}
                onClick={() => {
                  if (m.consent.isPending) return;
                  void submitConsent(false).catch(() => undefined);
                }}
              >
                {consentAct.refuseLabel}
              </button>
            </div>
            {/* 눈으로 보는 사람과 낭독기가 **같은 문장**을 받습니다. */}
            {consentBlocked !== null && (
              <p className="t13 phase-note" id="consent-why">
                {consentBlocked}
              </p>
            )}
            {/* ⭐ **막지 않고 적습니다** (결함 310) — 늦은 동의도 기록이라는
                결함 251 의 결정을 그대로 두고, 그것이 지나간 회의에 대한
                기록이라는 것만 말합니다. */}
            {consentAct.note !== null && (
              <p className="t13 phase-note" id="consent-phase">
                {consentAct.note}
              </p>
            )}
            {m.consent.isError && (
              <Problem>
                {describeActionFailure(
                  '녹음 동의 저장',
                  m.consent.error instanceof ApiError ? m.consent.error.status : null,
                  m.consent.error instanceof ApiError ? m.consent.error.detail : null,
                )}
              </Problem>
            )}
            <Disclosure summary="무엇에 동의하는 건가요">
              <p style={{ margin: '0 0 6px' }}>{captureModeView.speakerNote}</p>
              <p style={{ margin: 0 }}>
                녹음 동의는 이 회의의 음성을 기록·전사하는 동의이며, 원본 음성 보관 여부는
                별도 선택입니다. 설정에서 언제든 삭제할 수 있습니다.
              </p>
            </Disclosure>
          </div>
        </section>
        </>
        )}
      </div>
    </AppShell>
  );
}
