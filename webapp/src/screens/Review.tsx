import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { AppShell } from '../components/AppShell.tsx';
import { confirmAction } from '../components/ConfirmDialog.tsx';
import { describeMeetingStatus, meetingWhen } from '@lib/home/next.ts';
import type { MeetingSummary } from '../api/types.ts';
import {
  describeMissingSummary,
  reviewPhase,
  showsFinishReview,
  whyCannotFinishReview,
} from '@lib/review/phase.ts';
import { pendingNote, typeCounts } from '@lib/review/labels.ts';
import { highlightViews } from '@lib/review/highlights.ts';
import { plainText } from '@lib/ui/plain.ts';
import {
  SHARE_NOTE,
  inGivenOrder,
  notMeasurableText,
  shareText,
  skewText,
} from '@lib/review/speaking.ts';
import { labelInList } from '@lib/people/labels.ts';
import { Disclosure } from '../components/Disclosure.tsx';
import { EvidenceChip } from '../components/EvidenceChip.tsx';
import { Conditions, describeConditions, type Condition } from '../components/Conditions.tsx';
import { Why } from '../components/Why.tsx';
import { Picker } from '../components/Picker.tsx';
import { DatePicker } from '../components/DatePicker.tsx';
import {
  useCandidates,
  useMeeting,
  useMeetingMembers,
  useMeetingSemanticInefficiencies,
  useSpeaking,
  useUtteranceTypes,
  useUtteranceMutations,
  useCreateCandidate,
  useSubmitReview,
  useTimeline,
} from '../api/hooks.ts';
import {
  approvalBlockers,
  firstApprovalGap,
  approvalConditions,
  canUndoDecision,
  attentionAbout,
  attentionReasons,
  decisionPressed,
  describeBlocker,
  buildReviewPayload,
  effectiveAssignee,
  effectiveDeadline,
  effectiveTitle,
  describeSubmitResult,
  emptyDraft,
  laneCounts,
  reviewLane,
  sortForReview,
  summarize,
  confidenceReading,
  type Candidate,
  type Draft,
  type ReviewContext,
} from '@lib/review/candidates.ts';
import { audioNote, emptyTimelineNote, timelineRows, trackAudioUrl, type TimelineRow } from '@lib/review/timeline.ts';
import {
  missingNote,
  emptyEvidenceNote,
  splitEvidenceChips,
  withContext,
} from '@lib/review/evidence.ts';
import { agendaItems, issueViews } from '@lib/review/minutes.ts';
import { findingViews } from '@lib/review/findings.ts';
import { todayInTeamCalendar } from '@lib/time/calendar.ts';
import { Problem } from '../components/Problem.tsx';
import { draftStorageKey, parseDrafts, serializeDrafts } from '@lib/review/drafts.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';
import { withJosa } from '@lib/text/josa.ts';
import { meetingLabel } from '@lib/ui/naming.ts';
import { ApiError } from '../api/client.ts';

// 업무 후보 검토 — 3판 (지시서 07).
//
// 이 화면의 단 하나의 목적은 **후보를 승인/거절하는 것**입니다. 전사는
// 근거를 확인할 때 참조하는 것이라 옆에 둡니다 — 위에 쌓지 않습니다.
// AI 가 만든 것(점선 위)과 사람이 정하는 것(점선 아래)을 형태로 가릅니다.

/**
 * 검토하던 것.
 *
 * ⚠️ **새로고침 한 번에 전부 날아갔습니다** (결함 217). 재서 확인한 것 —
 * 담당자를 고르면 화면은 바뀌는데 **나간 요청이 0건**이고(그게 맞습니다,
 * 검토는 한 번에 확정하는 절차니까요), 새로고침하면 「미지정」으로
 * 돌아가며 **경고 대화상자도 0건**이었습니다. 후보가 열셋인 회의에서
 * 담당자와 마감일을 다 채운 뒤 실수로 새로고침하면 그 몇 분이 통째로
 * 사라집니다.
 *
 * 판단(무엇을 남기고 무엇을 버릴지)은 `@lib/review/drafts.ts` 에 있습니다.
 * 여기서는 읽고 쓰기만 합니다.
 */
function useDraftMap(meetingId: number, liveIds: readonly number[]) {
  const [drafts, setDrafts] = useState<ReadonlyMap<number, Draft>>(new Map());
  // 되살리기는 **후보 목록이 온 뒤에** 한 번만. 회의가 바뀌면 초기화합니다.
  const restoredForRef = useRef<number | null>(null);

  useEffect(() => {
    setDrafts(new Map());
    restoredForRef.current = null;
  }, [meetingId]);

  useEffect(() => {
    if (restoredForRef.current === meetingId || liveIds.length === 0) return;
    restoredForRef.current = meetingId;
    const saved = parseDrafts(sessionStorage.getItem(draftStorageKey(meetingId)), liveIds);
    if (saved.size > 0) setDrafts(saved);
  }, [meetingId, liveIds]);

  const persist = (next: ReadonlyMap<number, Draft>) => {
    try {
      if (next.size === 0) {
        sessionStorage.removeItem(draftStorageKey(meetingId));
      } else {
        sessionStorage.setItem(draftStorageKey(meetingId), serializeDrafts(next));
      }
    } catch {
      // 저장이 안 되는 브라우저(사생활 모드 등)에서도 검토는 되어야 합니다.
    }
  };

  const update = (id: number, patch: Partial<Draft>) => {
    setDrafts((prev) => {
      const next = new Map(prev);
      next.set(id, { ...(prev.get(id) ?? emptyDraft()), ...patch });
      try {
        sessionStorage.setItem(draftStorageKey(meetingId), serializeDrafts(next));
      } catch {
        // 저장이 안 되는 브라우저(사생활 모드 등)에서도 검토는 되어야 합니다.
      }
      return next;
    });
  };

  /** 일부 실패 시 실패한 후보 초안만 남깁니다. */
  const keepOnly = (keepIds: ReadonlySet<number>) => {
    setDrafts((prev) => {
      const next = new Map<number, Draft>();
      for (const [id, d] of prev) {
        if (keepIds.has(id)) next.set(id, d);
      }
      persist(next);
      return next;
    });
  };

  /** 확정에 성공했으면 초안은 이미 뜻이 없습니다. */
  const clear = () => {
    setDrafts(new Map());
    try {
      sessionStorage.removeItem(draftStorageKey(meetingId));
    } catch {
      /* 위와 같은 이유 */
    }
  };

  return { drafts, update, clear, keepOnly };
}

/**
 * 근거 칩 묶음 — **다 펼치지 않습니다** (UI 패스 v3).
 *
 * 근거 열둘이 두 줄로 깔리면 회의 내용보다 숫자가 먼저 보입니다. 몇 개까지
 * 펼칠지는 `@lib` 의 `splitEvidenceChips` 가 정하고, 나머지는 「+N」 뒤에
 * 있습니다 — **감추는 것이 아니라 접는 것**입니다.
 */
function EvidenceChips({ ids, onOpen }: { ids: number[]; onOpen: (id: number) => void }) {
  const [open, setOpen] = useState(false);
  const { head, rest } = splitEvidenceChips(ids);
  const shown = open ? ids : head;
  return (
    <span className="cand__chips">
      {shown.map((id) => (
        <EvidenceChip key={id} id={`#${id}`} onOpen={() => onOpen(id)} />
      ))}
      {rest.length > 0 && !open && (
        <button type="button" className="chip chip--more" onClick={() => setOpen(true)}>
          +{rest.length}
        </button>
      )}
    </span>
  );
}

export default function Review() {
  const params = useParams();
  const [searchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const rawMeetingId = Number(params['meetingId']);
  const hasValidId = Number.isInteger(rawMeetingId) && rawMeetingId > 0;
  const meetingId = hasValidId ? rawMeetingId : 0;
  const rawDeepLinkUtterance = Number(searchParams.get('utterance'));
  const deepLinkParamUtterance =
    Number.isInteger(rawDeepLinkUtterance) && rawDeepLinkUtterance > 0 ? rawDeepLinkUtterance : null;
  const rawDeepLinkT = searchParams.get('t');
  const deepLinkParamSec =
    rawDeepLinkT !== null && rawDeepLinkT.trim() !== '' && Number.isFinite(Number(rawDeepLinkT))
      ? Math.max(0, Number(rawDeepLinkT))
      : null;

  const meeting = useMeeting(hasValidId ? meetingId : undefined);
  const cachedMeeting = useMemo(() => {
    const entries = queryClient.getQueriesData<MeetingSummary[]>({ queryKey: ['projects'] });
    for (const [key, list] of entries) {
      if (!Array.isArray(list) || key[2] !== 'meetings') continue;
      const found = list.find((m) => m.meeting_id === meetingId);
      if (found) return { summary: found, projectId: typeof key[1] === 'number' ? key[1] : undefined };
    }
    return undefined;
  }, [queryClient, meetingId]);
  const candidatesQuery = useCandidates(meetingId);
  const timeline = useTimeline(meetingId);
  const membersQuery = useMeetingMembers(meetingId);
  // ⛔ **SPA 가 이 둘을 안 부르고 있었습니다** (결함 352). 레거시 검토는
  //    부르고 있었고, 라우트 가드가 두 뿌리를 **한 자루에 담아 세어**
  //    초록이었습니다 — 결함 321 과 같은 모양입니다.
  const tally = useUtteranceTypes(meetingId);
  const speaking = useSpeaking(meetingId);
  const semanticInefficiencies = useMeetingSemanticInefficiencies(
    hasValidId ? meetingId : undefined,
    meeting.data?.status === 'needs_review' || meeting.data?.status === 'confirmed',
  );
  const submit = useSubmitReview(meetingId);
  const createCandidate = useCreateCandidate(meetingId);
  const utteranceMutations = useUtteranceMutations(meetingId);
  const [editingSpeakerUtteranceId, setEditingSpeakerUtteranceId] = useState<number | null>(null);
  const [reassignError, setReassignError] = useState<string | null>(null);
  const [candidateUtteranceId, setCandidateUtteranceId] = useState<number | null>(null);
  const [candTitle, setCandTitle] = useState('');
  const [candAssigneeId, setCandAssigneeId] = useState<string | null>(null);
  const [candDeadline, setCandDeadline] = useState('');
  const [candNote, setCandNote] = useState<string | null>(null);
  const [candError, setCandError] = useState<string | null>(null);
  const [intentFilter, setIntentFilter] = useState<string | null>(null);
  const [deepLinkUtteranceId, setDeepLinkUtteranceId] = useState<number | null>(null);
  const deepLinkAppliedRef = useRef<string | null>(null);
  const [noticeDismissed, setNoticeDismissed] = useState<boolean>(() => {
    try {
      return window.sessionStorage.getItem('tf_review_notice_dismissed') === '1';
    } catch {
      return false;
    }
  });
  const [lastBatchRejectIds, setLastBatchRejectIds] = useState<number[]>([]);

  const candidates = useMemo(
    () => sortForReview(candidatesQuery.data ?? []),
    [candidatesQuery.data],
  );
  /* 되살릴 초안을 거를 기준 — **지금 화면에 있는 후보**입니다. 그 사이에
     누가 처리해 버린 후보의 초안은 이미 뜻이 없습니다 (결함 217). */
  const liveIds = useMemo(() => candidates.map((c) => c.id), [candidates]);

  /* ⚠️ **못 받았는데 「업무 후보 0건 · 기록된 발화가 없습니다」 라고
     했습니다** (결함 224). 새로 가입한 사람이 남의 회의 주소를 열면 서버는
     403 인데, 화면은 빈 검토 화면을 그리고 **왜 비었는지 이유까지 지어
     냈습니다** — "녹음이 아직 처리되지 않았거나, 녹음 없이 열린
     회의입니다". 그건 사실이 아닙니다. 셋 중 가장 나쁜 자리입니다:
     0 을 단언하는 데서 그치지 않고 **틀린 설명**을 붙였습니다. */
  const loadError = meeting.error ?? candidatesQuery.error ?? timeline.error;
  const cannotLoad = !hasValidId
    ? describeLoadFailure('회의', 404)
    : loadError == null
      ? null
      : describeLoadFailure('회의', loadError instanceof ApiError ? loadError.status : null);

  const { drafts, update, clear: clearDrafts, keepOnly: keepFailedDrafts } = useDraftMap(meetingId, liveIds);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [submitNote, setSubmitNote] = useState<string | null>(null);
  const [submitFailures, setSubmitFailures] = useState<string[]>([]);
  const rowRefs = useRef(new Map<number, HTMLDivElement>());
  const listRef = useRef<HTMLDivElement | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playingId, setPlayingId] = useState<number | null>(null);
  const [audioPaused, setAudioPaused] = useState(false);
  const [audioError, setAudioError] = useState<string | null>(null);
  const [playbackRate, setPlaybackRate] = useState<1 | 1.25 | 1.5 | 2>(1);
  const [audioProgress, setAudioProgress] = useState<{
    id: number;
    currentSec: number;
    startSec: number;
    endSec: number;
  } | null>(null);
  const [mobileTab, setMobileTab] = useState<'candidates' | 'transcript' | 'evidence'>('candidates');
  const [evidenceDrawerOpen, setEvidenceDrawerOpen] = useState(false);

  useEffect(() => {
    setSelectedId(null);
    setEvidenceDrawerOpen(false);
    setSubmitNote(null);
    setSubmitFailures([]);
    setEditingSpeakerUtteranceId(null);
    setCandidateUtteranceId(null);
    setCandNote(null);
    setCandError(null);
    setReassignError(null);
    setIntentFilter(null);
    setDeepLinkUtteranceId(null);
    deepLinkAppliedRef.current = null;
    setLastBatchRejectIds([]);
    setPlayingId(null);
    setAudioPaused(false);
    setAudioProgress(null);
    setAudioError(null);
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.onloadedmetadata = null;
      audioRef.current.ontimeupdate = null;
      audioRef.current.onended = null;
    }
  }, [meetingId]);
  const members = membersQuery.data ?? [];
  const context: ReviewContext = useMemo(
    () => ({ memberIds: members.map((m) => m.user_id), today: todayInTeamCalendar() }),
    [members],
  );

  // PERF-008: O(1) 발화 조회 Map 사전 계산 (렌더 루프 내 .find() 제거)
  const utteranceById = useMemo(
    () => new Map((timeline.data?.utterances ?? []).map((u) => [u.id, u])),
    [timeline.data?.utterances],
  );

  // UX-001: 반복 논의/관찰은 상단 통합 패널 한 곳에서만 표시하고 타임라인에는 발언만 표시합니다.
  const rows: TimelineRow[] = useMemo(
    () => timelineRows(timeline.data?.utterances ?? [], []),
    [timeline.data],
  );
  const visibleRows: TimelineRow[] = useMemo(() => {
    if (intentFilter === null) return rows;
    return rows.filter(
      (row) =>
        row.kind === 'utterance' &&
        utteranceById.get(row.view.id)?.utterance_type === intentFilter,
    );
  }, [rows, intentFilter, utteranceById]);

  const clipByUtterance = useMemo(() => {
    const map = new Map<number, { trackId: number; startSec: number; endSec: number }>();
    for (const row of rows) {
      if (row.kind === 'utterance' && row.clip !== null) map.set(row.view.id, row.clip);
    }
    return map;
  }, [rows]);

  // FE-003: 규칙 기반 관찰 + bge-m3 의미 기반 비효율 신호를 한 곳에 통합 (중복 제거)
  const ruleObservations = useMemo(
    () => findingViews(meeting.data?.findings ?? []),
    [meeting.data?.findings],
  );
  const semanticObservations = useMemo(() => {
    const signals = semanticInefficiencies.data?.signals ?? [];
    const ruleKeys = new Set(
      ruleObservations.map((r) => `${r.kind}:${r.evidence.slice().sort((a, b) => a - b).join(',')}`),
    );
    return signals.filter((sig) => {
      if (sig.method !== 'semantic' && ruleObservations.length > 0) {
        const key = `${sig.kind}:${sig.utterance_ids.slice().sort((a, b) => a - b).join(',')}`;
        if (ruleKeys.has(key)) return false;
      }
      return true;
    });
  }, [semanticInefficiencies.data?.signals, ruleObservations]);
  const totalObservationCount = ruleObservations.length + semanticObservations.length;

  // 어느 발화가 근거로 쓰였는가 — 전사에 인디고 점을 찍는 근거.
  const evidenceIds = useMemo(() => {
    const all = new Set<number>();
    for (const c of candidates) for (const id of c.evidence_utterance_ids) all.add(id);
    return all;
  }, [candidates]);
  const selected = candidates.find((c) => c.id === selectedId) ?? null;
  const selectedEvidence = useMemo(
    () => new Set(selected?.evidence_utterance_ids ?? []),
    [selected],
  );

  const reduceMotion =
    typeof window !== 'undefined' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  // FE-002: 통합 검색 Q&A 인용 링크(?utterance=<id>&t=<sec>) 딥링크 자동 스크롤 및 강조
  useEffect(() => {
    if (!timeline.isSuccess) return;
    if (deepLinkParamUtterance === null && deepLinkParamSec === null) return;
    const key = `${meetingId}:${deepLinkParamUtterance ?? ''}:${deepLinkParamSec ?? ''}`;
    if (deepLinkAppliedRef.current === key) return;
    const utterances = timeline.data?.utterances ?? [];
    if (utterances.length === 0) return;

    let targetId: number | null = null;
    if (deepLinkParamUtterance !== null && utteranceById.has(deepLinkParamUtterance)) {
      targetId = deepLinkParamUtterance;
    } else if (deepLinkParamSec !== null) {
      const targetMs = deepLinkParamSec * 1000;
      let best = utterances[0]!;
      let bestDiff = Math.abs(best.start_ms - targetMs);
      for (const u of utterances) {
        const diff = Math.abs(u.start_ms - targetMs);
        if (diff < bestDiff) {
          best = u;
          bestDiff = diff;
        }
      }
      targetId = best.id;
    }
    if (targetId === null) return;
    deepLinkAppliedRef.current = key;
    setIntentFilter(null);
    setDeepLinkUtteranceId(targetId);
    setMobileTab('transcript');
    requestAnimationFrame(() => {
      rowRefs.current.get(targetId!)?.scrollIntoView({
        behavior: reduceMotion ? 'auto' : 'smooth',
        block: 'center',
      });
    });
  }, [
    meetingId,
    timeline.isSuccess,
    timeline.data?.utterances,
    utteranceById,
    deepLinkParamUtterance,
    deepLinkParamSec,
    reduceMotion,
  ]);

  const jumpToUtterance = (id: number) => {
    setIntentFilter(null);
    setDeepLinkUtteranceId(id);
    setMobileTab('transcript');
    requestAnimationFrame(() => {
      rowRefs.current.get(id)?.scrollIntoView({
        behavior: reduceMotion ? 'auto' : 'smooth',
        block: 'center',
      });
    });
  };

  const select = (candidate: Candidate | null) => {
    setSelectedId(candidate?.id ?? null);
    const first = candidate?.evidence_utterance_ids[0];
    if (first !== undefined) {
      rowRefs.current.get(first)?.scrollIntoView({
        behavior: reduceMotion ? 'auto' : 'smooth',
        block: 'center',
      });
    }
  };

  // 키보드 순회 — J/K(또는 화살표)로 다음/이전, Enter 등록, Esc 해제.
  // ⚠️ 입력칸 안에서 타이핑할 때 `j`/`k`/화살표가 후보 이동으로 가로채지면 안 됩니다.
  const onListKeyDown = (e: React.KeyboardEvent) => {
    if (candidates.length === 0) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const target = e.target as HTMLElement | null;
    if (target !== null) {
      const tag = target.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable) {
        return;
      }
    }
    const idx = candidates.findIndex((c) => c.id === selectedId);
    if (e.key === 'j' || e.key === 'ArrowDown') {
      e.preventDefault();
      select(candidates[Math.min(idx + 1, candidates.length - 1)] ?? null);
    } else if (e.key === 'k' || e.key === 'ArrowUp') {
      e.preventDefault();
      select(candidates[Math.max(idx - 1, 0)] ?? null);
    } else if (e.key === 'Escape') {
      select(null);
    } else if (e.key === 'Enter' && selected) {
      if (target?.tagName === 'BUTTON') return;
      e.preventDefault();
      const draft = drafts.get(selected.id) ?? emptyDraft();
      if (approvalBlockers(selected, draft, context).length === 0) {
        update(selected.id, { decision: 'approve' });
      }
    }
  };

  const hasAudio = timeline.data?.has_audio ?? false;

  const playClip = (utteranceId: number) => {
    const clip = clipByUtterance.get(utteranceId);
    const audio = audioRef.current;
    if (!hasAudio || !clip || !audio) return;
    setAudioError(null);
    const handlePlayError = () => {
      setPlayingId(null);
      setAudioPaused(false);
      setAudioProgress(null);
      setAudioError('원본 녹음 파일을 재생할 수 없습니다 — 파일이 삭제되었거나 브라우저가 오디오 형식을 지원하지 않습니다.');
    };
    if (playingId === utteranceId && !audio.paused) {
      audio.pause();
      setAudioPaused(true);
      return;
    }
    if (playingId === utteranceId && audio.paused) {
      audio.playbackRate = playbackRate;
      void audio.play().catch(handlePlayError);
      setAudioPaused(false);
      return;
    }
    const targetUrl = trackAudioUrl('', meetingId, clip.trackId);
    const absoluteTarget = new URL(targetUrl, window.location.origin).href;
    const sameSrc = audio.src === absoluteTarget && audio.readyState >= 1;

    setAudioPaused(false);
    setAudioProgress({ id: utteranceId, currentSec: clip.startSec, startSec: clip.startSec, endSec: clip.endSec });
    audio.ontimeupdate = () => {
      setAudioProgress({
        id: utteranceId,
        currentSec: audio.currentTime,
        startSec: clip.startSec,
        endSec: clip.endSec,
      });
      if (audio.currentTime >= clip.endSec) {
        audio.pause();
        setPlayingId(null);
        setAudioPaused(false);
      }
    };
    audio.onended = () => {
      setPlayingId(null);
      setAudioPaused(false);
    };
    const seekAndPlay = () => {
      audio.playbackRate = playbackRate;
      try {
        audio.currentTime = clip.startSec;
      } catch {
        // 일부 스트림은 seekable 메타데이터가 늦게 도착합니다.
      }
      void audio.play().catch(handlePlayError);
    };
    if (sameSrc) {
      seekAndPlay();
    } else {
      audio.onloadedmetadata = () => {
        audio.onloadedmetadata = null;
        seekAndPlay();
      };
      audio.src = targetUrl;
      audio.load();
    }
    setPlayingId(utteranceId);
  };

  const stopClip = () => {
    const audio = audioRef.current;
    if (audio) {
      audio.pause();
      audio.onloadedmetadata = null;
      audio.ontimeupdate = null;
      audio.onended = null;
    }
    setPlayingId(null);
    setAudioPaused(false);
    setAudioProgress(null);
  };

  const cycleRate = () => {
    const rates: Array<1 | 1.25 | 1.5 | 2> = [1, 1.25, 1.5, 2];
    const next = rates[(rates.indexOf(playbackRate) + 1) % rates.length] ?? 1;
    setPlaybackRate(next);
    if (audioRef.current) audioRef.current.playbackRate = next;
  };

  /* ⛔ **화면이 회의 상태를 안 봤습니다** (결함 232). 후보가 0건이면
     끝난 회의에도 「회의 처리가 끝나면 AI 초안이 여기 올라옵니다」라고
     했습니다 — 방금 업무 셋을 확정한 사람에게. 판단은 `@lib` 에. */
  const phase = reviewPhase(meeting.data?.status);
  const lanes = laneCounts(candidates, drafts);
  const summary = summarize(candidates, drafts, context);
  /* ⚠️ 「왜 지금 못 끝내나」는 `@lib` 이 정합니다 (결함 366) — 화면 코드에는
     자동 검사가 없어서, 여기서 짜면 후보가 **처음부터 0건**인 회의에게
     「결정한 후보가 없습니다」라고 하는 것 같은 문장이 조용히 남습니다. */
  const submitBlockedReason = whyCannotFinishReview({
    status: meeting.data?.status,
    lanes,
    summary,
  });

  const approveCandidate = (id: number) => {
    update(id, { decision: 'approve' });
  };

  const batchApproveReady = () => {
    candidates.forEach((c) => {
      const d = drafts.get(c.id) ?? emptyDraft();
      if (d.decision === 'pending' && approvalBlockers(c, d, context).length === 0) {
        approveCandidate(c.id);
      }
    });
  };

  const batchRejectRemaining = async () => {
    const pendingIds = candidates
      .filter((c) => (drafts.get(c.id) ?? emptyDraft()).decision === 'pending')
      .map((c) => c.id);
    if (pendingIds.length === 0) return;
    const ok = await confirmAction({
      title: '남은 후보 일괄 거절',
      message: `아직 결정하지 않은 후보 ${pendingIds.length}건을 모두 거절 표시할까요? '검토 끝내기' 전까지는 되돌릴 수 있습니다.`,
      confirmLabel: '모두 거절 표시',
      tone: 'danger',
    });
    if (!ok) return;
    pendingIds.forEach((id) => update(id, { decision: 'reject' }));
    setLastBatchRejectIds(pendingIds);
  };

  const undoBatchReject = () => {
    lastBatchRejectIds.forEach((id) => update(id, { decision: 'pending' }));
    setLastBatchRejectIds([]);
  };

  const onSubmit = () => {
    try {
      const payload = buildReviewPayload(candidates, drafts, context);
      setSubmitFailures([]);
      submit.mutate(payload, {
        onError: (error) => {
          setSubmitNote(
            describeActionFailure(
              '검토 확정',
              error instanceof ApiError ? error.status : null,
              error instanceof ApiError ? error.detail : null,
            ),
          );
        },
        onSuccess: (result) => {
          const failureEntries = Object.entries(result.failures ?? {});
          setSubmitNote(
            describeSubmitResult(
              result.approved_count,
              result.approved_task_ids,
              payload.items.filter((i) => i.approve).length,
            ),
          );
          if (failureEntries.length > 0) {
            const failedIds = new Set<number>();
            const lines: string[] = [];
            for (const [cidStr, codes] of failureEntries) {
              const cid = Number(cidStr);
              if (Number.isFinite(cid)) failedIds.add(cid);
              const cand = candidates.find((c) => c.id === cid);
              const label = cand ? cand.title : `후보 #${cidStr}`;
              const reasons = (codes ?? []).map((code) => describeBlocker(code)).join(', ');
              lines.push(`${label}: ${reasons}`);
            }
            setSubmitFailures(lines);
            keepFailedDrafts(failedIds);
            return;
          }
          setSelectedId(null);
          setLastBatchRejectIds([]);
          clearDrafts();
        },
      });
    } catch (e) {
      setSubmitNote(e instanceof Error ? e.message : '제출하지 못했습니다');
    }
  };

  /* ⚠️ 예전에는 `?? '회의 검토'` 였습니다 (결함 285) — 로비는 같은
     회의를 「회의 준비」라고 불렀습니다. 이름은 `@lib` 한 벌. */
  const title = meetingLabel(
    meeting.data?.title ?? cachedMeeting?.summary.title,
    meeting.data?.id ?? meetingId,
  );
  const note = audioNote(timeline.data?.has_audio ?? false, rows);

  if (cannotLoad === null && (meeting.isPending || candidatesQuery.isPending)) {
    return (
      <AppShell
        title={
          meeting.data?.title || cachedMeeting?.summary.title
            ? title
            : '회의 불러오는 중…'
        }
        projectId={meeting.data?.project_id ?? cachedMeeting?.projectId}
      >
        <div className="panes">
          <section className="pane">
            <div className="pane__body">
              <div className="empty">회의 정보와 업무 후보를 불러오는 중입니다…</div>
            </div>
          </section>
        </div>
      </AppShell>
    );
  }

  const reviewStatusChip = (() => {
    const st = meeting.data?.status;
    if (st === 'pending') {
      return meeting.data && meetingWhen(meeting.data).planned ? '예정 · 녹음 전' : '녹음 전';
    }
    if (st === 'queued' || st === 'processing' || st === 'failed') {
      return describeMeetingStatus(st);
    }
    if (st === 'needs_review' && lanes.all === 0) {
      return '후보 없음';
    }
    return '검토 완료';
  })();

  const reviewTabs: ReadonlyArray<{
    key: 'transcript' | 'candidates' | 'evidence';
    label: string;
  }> = [
    { key: 'transcript', label: `대화록 (${rows.length})` },
    { key: 'candidates', label: `후보 (${candidates.length})` },
    {
      key: 'evidence',
      label: `근거${selected ? ` (${selected.evidence_utterance_ids.length})` : ''}`,
    },
  ];

  return (
    <AppShell
      /* ⚠️ 머리줄도 **숫자를 단언하면 안 됩니다** (결함 224). 못 받았는데
         「업무 후보 0건」 이라고 적으면 판을 가려 놓은 것이 무색합니다. */
      title={cannotLoad === null ? `${title} · 업무 후보 ${lanes.all}건` : title}
      meta={
        cannotLoad === null ? (
          <span className="meta-chips">
            {lanes.pending > 0 ? (
            <span className="meta-chip meta-chip--highlight">
              검토 필요 <strong>{lanes.pending}</strong>
            </span>
            ) : (
              <span className="meta-chip">{reviewStatusChip}</span>
            )}
            {lanes.all > 0 && (
              <span className="meta-chip">
                등록 <strong>{lanes.approve}</strong> · 거절 <strong>{lanes.reject}</strong>
              </span>
            )}
          </span>
        ) : undefined
      }
      projectId={meeting.data?.project_id ?? cachedMeeting?.projectId}
      actions={
        <div className="appbar__actions">
          {cannotLoad === null &&
          !showsFinishReview(lanes) &&
          phase.go !== null &&
          (phase.go.screen !== 'kanban' || meeting.data !== undefined) ? (
            <Link
              className="btn btn--secondary btn--sm"
              to={
                phase.go.screen === 'kanban'
                  ? `/project/${meeting.data!.project_id}/kanban`
                  : `/meeting/${meetingId}/lobby`
              }
            >
              {phase.go.label}
            </Link>
          ) : null}
          {cannotLoad !== null || !showsFinishReview(lanes) ? null : (
          <>
          {/* v2 F10 — 검토 끝내기 버튼은 모든 후보의 결정(등록 또는 거절)이
              완료된 뒤에만 열리는 마무리 버튼입니다(`검토 끝내기`).
              불필요한 후보는 `남은 후보 일괄 거절`로 한 번에 정리할 수 있고,
              담당자/마감이 채워진 후보는 `준비된 후보 일괄 등록`으로 다룰 수 있으나,
              최종 제출은 모든 건의 처리가 끝난 뒤 사람이 확인하여 마무리합니다. */}
          {submitBlockedReason !== null && (
            <Problem id="submit-reason" tone="incomplete" inline>
              {lanes.pending > 0 ? `${lanes.pending}건 미결정 · 모두 승인·거절 필요` : submitBlockedReason}
            </Problem>
          )}
          {/* ⚠️ `disabled` 가 아니라 `aria-disabled` 입니다 — 카드의 `등록`
              버튼과 같은 규칙입니다. 비활성 버튼은 포커스를 못 받아 낭독기에
              사유를 못 전합니다(GOV.UK). 누르면 아직 안 정한 첫 후보로
              데려다 줍니다. */}
          <button
            type="button"
            className={`btn btn--primary${submitBlockedReason !== null ? ' btn--unmet' : ''}`}
            aria-disabled={submitBlockedReason !== null || submit.isPending}
            aria-describedby={submitBlockedReason !== null ? 'submit-reason' : undefined}
            title={submitBlockedReason ?? undefined}
            onClick={() => {
              if (submit.isPending) return;
              if (submitBlockedReason !== null) {
                const first = candidates.find(
                  (c) => (drafts.get(c.id)?.decision ?? 'pending') === 'pending',
                );
                if (first !== undefined) {
                  setSelectedId(first.id);
                  setMobileTab('candidates');
                  document.getElementById(`cand-${first.id}`)?.scrollIntoView({ block: 'center' });
                }
                return;
              }
              onSubmit();
            }}
          >
            {submit.isPending ? '저장 중…' : '검토 끝내기'}
          </button>
          </>
          )}
        </div>
      }
    >
      <audio
        ref={audioRef}
        hidden
        onError={() => {
          setPlayingId(null);
          setAudioPaused(false);
          setAudioProgress(null);
          setAudioError('원본 녹음 파일을 재생할 수 없습니다 — 파일이 삭제되었거나 오디오를 불러오는 데 실패했습니다.');
        }}
      />
      {cannotLoad === null && (
        <div className="tf-mobile-review-tabs" role="tablist" aria-label="검토 패널 전환">
          {reviewTabs.map((t, index) => (
            <button
              key={t.key}
              id={`review-tab-${t.key}`}
              type="button"
              role="tab"
              aria-selected={mobileTab === t.key}
              aria-controls={`review-panel-${t.key}`}
              tabIndex={mobileTab === t.key ? 0 : -1}
              className={`tf-mobile-review-tab ${mobileTab === t.key ? 'is-active' : ''}`}
              onClick={() => setMobileTab(t.key)}
              onKeyDown={(e) => {
                if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
                e.preventDefault();
                const next =
                  e.key === 'Home'
                    ? reviewTabs[0]!
                    : e.key === 'End'
                      ? reviewTabs[reviewTabs.length - 1]!
                      : reviewTabs[
                          (index + (e.key === 'ArrowRight' ? 1 : reviewTabs.length - 1)) %
                            reviewTabs.length
                        ]!;
                setMobileTab(next.key);
                document.getElementById(`review-tab-${next.key}`)?.focus();
              }}
            >
              {t.label}
            </button>
          ))}
        </div>
      )}
      <div className="panes">
        {cannotLoad !== null ? (
          <section className="pane">
            <div className="pane__body">
              <div className="empty">{cannotLoad}</div>
            </div>
          </section>
        ) : (
        <>
        {/* 좌 — 회의 내용. 통계·요약은 접고 전사가 주인공. */}
        <section
          id="review-panel-transcript"
          className={`pane pane--transcript${mobileTab !== 'transcript' ? ' tf-mobile-pane-hidden' : ''}`}
          aria-label="회의 내용"
        >
          <div className="pane__head">
            <h2 className="pane__title">회의 내용</h2>
            <span className="pane__count">
              {intentFilter !== null ? `${visibleRows.length}/${rows.length}` : rows.length}
            </span>
            {/* ⚠️ 왼쪽 시각(`0:01`·`12:00`)은 **회의 시작 후**입니다. 단위가
                없으면 `12:00` 이 낮 열두 시로 읽힙니다 — 줄마다 단위를
                붙이면 글자가 스무 배로 늘어나므로 **머리말에서 한 번**
                말합니다 (UI 패스 v3). */}
            <span className="pane__hint">시작 후 분:초</span>
          </div>
          {hasAudio && audioProgress !== null && (
            <div className="tl-player" role="region" aria-label="발언 구간 재생 막대">
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                onClick={() => playClip(audioProgress.id)}
              >
                <span aria-hidden="true">
                  {playingId === audioProgress.id && !audioPaused ? '⏸' : '▶'}
                </span>{' '}
                {playingId === audioProgress.id && !audioPaused ? '일시정지' : '다시 재생'}
              </button>
              <span className="t12 num muted" style={{ whiteSpace: 'nowrap' }}>
                발언 #{audioProgress.id}
              </span>
              <input
                type="range"
                className="tl-player__range"
                aria-label="재생 위치 이동"
                min={audioProgress.startSec}
                max={Math.max(audioProgress.startSec + 0.1, audioProgress.endSec)}
                step={0.1}
                value={Math.min(
                  Math.max(audioProgress.currentSec, audioProgress.startSec),
                  Math.max(audioProgress.startSec + 0.1, audioProgress.endSec),
                )}
                onChange={(e) => {
                  const sec = Number(e.target.value);
                  if (audioRef.current) audioRef.current.currentTime = sec;
                  setAudioProgress((prev) => (prev ? { ...prev, currentSec: sec } : null));
                }}
              />
              <span className="t12 num" style={{ whiteSpace: 'nowrap' }}>
                {Math.max(0, audioProgress.currentSec - audioProgress.startSec).toFixed(1)}s /{' '}
                {Math.max(0.1, audioProgress.endSec - audioProgress.startSec).toFixed(1)}s
              </span>
              <button
                type="button"
                className="btn btn--ghost btn--sm num"
                onClick={cycleRate}
                title="재생 속도 바꾸기"
              >
                {playbackRate.toFixed(playbackRate % 1 === 0 ? 1 : 2).replace(/\.00$/, '.0')}x
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                onClick={stopClip}
                aria-label="재생 막대 닫기"
              >
                <span aria-hidden="true">✕</span>
              </button>
            </div>
          )}
          <div className="pane__body">
            {meeting.data && (
              <>
                <Disclosure
                  summary={`요약 · 핵심 구간 ${highlightViews(meeting.data.highlights ?? []).length} · 다음 안건 ${agendaItems(meeting.data.next_agenda).length} · 미해결 항목 ${issueViews(meeting.data.unresolved_issues).length}`}
                >
                  {/* ⛔ 예전에는 여기 한 문장이 박혀 있었습니다 (결함 284) —
                      「처리가 끝나면 여기 담깁니다」. 검토까지 끝난 회의와
                      처리에 **실패한** 회의에도 그렇게 말했습니다. 바로 옆
                      후보 칸은 이 병을 이미 고쳤는데(`reviewPhase`) 요약
                      칸만 남아 있었습니다. 판단은 `@lib`. */}
                  <p>{meeting.data.summary ?? describeMissingSummary(meeting.data.status)}</p>
                  {highlightViews(meeting.data.highlights ?? []).map((hl, idx) => (
                    <p key={`hl-${idx}-${hl.summary}`}>
                      <strong>{hl.label}</strong>
                      {hl.at !== null && (
                        <>
                          {' '}
                          (<span className="num">{hl.at}</span>)
                        </>
                      )}{' '}
                      — {hl.summary}
                      {' · 근거 '}
                      <EvidenceChips ids={hl.evidence} onOpen={jumpToUtterance} />
                    </p>
                  ))}
                  {agendaItems(meeting.data.next_agenda).map((item) => (
                    <p key={item}>다음 안건 — {item}</p>
                  ))}
                  {issueViews(meeting.data.unresolved_issues).map((issue) => (
                    <p key={issue.content}>
                      미해결 항목 — {issue.content}
                      {issue.at !== null && (
                        <>
                          {' '}
                          (<span className="num">{issue.at}</span>)
                        </>
                      )}{' '}
                      {/* ⭐ **칩으로 엽니다** (결함 420). 예전에는 「근거
                          1건」이라고 **적기만** 했습니다 — 아래 관찰 줄과
                          후보 카드는 같은 값을 처음부터 칩으로 열고
                          있었으니, 같은 화면 안에서 셋 중 하나만 막힌
                          것입니다. 서버가 번호를 싣는 이유가 바로 「사람이
                          확인할 수 있게」입니다(`UnresolvedIssueOut`). */}
                      {issue.evidence.length === 0 ? (
                        <span className="muted">· 근거 없음</span>
                      ) : (
                        /* ⚠️ **축 이름을 눈에도 남깁니다** (결함 395). 칩만
                           그리면 눈에는 맨 숫자 `#5` 뿐이고 「근거」는
                           `aria-label` 에만 있습니다 — 귀가 눈보다 많이
                           아는 상태입니다. */
                        <>
                          {'· 근거 '}
                          <EvidenceChips ids={issue.evidence} onOpen={jumpToUtterance} />
                        </>
                      )}
                    </p>
                  ))}
                </Disclosure>
                {totalObservationCount > 0 && (
                  <Disclosure summary={`눈에 띈 구간 ${totalObservationCount}건`}>
                    <p className="t12 muted" style={{ marginBottom: 'var(--sp-2)' }}>
                      자동으로 짚어낸 구간입니다. 실제 문제 여부는 팀이 판단하세요.
                    </p>
                    <ul className="tf-obs-list">
                      {ruleObservations.map((view, idx) => (
                        <li key={`rule-${view.kind}-${idx}`} className="t13">
                          <div className="tf-obs-list__head">
                            <strong>{view.title}</strong>
                            <span className="tf-obs-badge">규칙 분석</span>
                            {view.at !== null && (
                              <span className="num muted"> · {view.at}</span>
                            )}
                          </div>
                          {view.what !== null && <p className="t12" style={{ margin: '2px 0' }}>{view.what}</p>}
                          {view.why !== null && <p className="t12 muted" style={{ margin: '2px 0' }}>{view.why}</p>}
                          {view.evidence.length > 0 && (
                            <EvidenceChips ids={view.evidence} onOpen={jumpToUtterance} />
                          )}
                        </li>
                      ))}
                      {semanticObservations.map((sig, idx) => (
                        <li key={`sem-${sig.kind}-${idx}`} className="t13">
                          <div className="tf-obs-list__head">
                            <strong>{sig.kind_ko || sig.kind}</strong>
                            <span
                              className={`tf-obs-badge${sig.method === 'semantic' ? ' tf-obs-badge--semantic' : ''}`}
                            >
                              {sig.method === 'semantic' ? '의미 유사도' : '규칙 분석'}
                            </span>
                            {sig.method === 'semantic' && Number.isFinite(sig.score) && (
                              <span className="num muted"> · {Math.round(sig.score * 100)}%</span>
                            )}
                          </div>
                          {sig.detail && <p className="t12 muted" style={{ margin: '2px 0' }}>{sig.detail}</p>}
                          {sig.utterance_ids.length > 0 && (
                            <EvidenceChips ids={sig.utterance_ids} onOpen={jumpToUtterance} />
                          )}
                        </li>
                      ))}
                    </ul>
                  </Disclosure>
                )}
                {/* ⭐ **무슨 말이 오갔나** (정의서 §10 · `REVIEW-005`) — 결함 352.
                    이 판의 머리 주석은 「통계·요약은 **접고** 전사가 주인공」
                    인데, 요약만 접혀 있고 통계는 **아예 없었습니다.**
                    레거시 검토는 처음부터 그리고 있었습니다.

                    ⚠️ **사람 이름이 여기 없습니다.** 회의 단위로만 셉니다 —
                    사람별로 세면 그 순간 「누가 제일 많이 제안했나」 표가
                    되고, 그건 불변식 ①(순위·리더보드 금지)입니다. 서버도
                    사람별 건수를 안 줍니다.

                    ⚠️ **막대를 안 그립니다.** 값을 같은 축 위에 늘어놓으면
                    그게 곧 순위표입니다 — 값은 글자로. */}
                {tally.data !== undefined && tally.data.total > 0 && (
                  <Disclosure summary="무슨 말이 오갔나">
                    {/* 안 잰 것을 0 옆에 두지 않습니다 — 따로 적습니다. */}
                    {pendingNote(tally.data.unclassified, tally.data.total) !== null && (
                      <p className="t12 gap">
                        {pendingNote(tally.data.unclassified, tally.data.total)}
                      </p>
                    )}
                    <ul className="tally">
                      {typeCounts(tally.data.labels)
                        .filter((row) => row.count > 0)
                        .map((row) => (
                          <li key={row.type} className={row.zero ? 'tally--zero' : undefined}>
                            <span>{row.label}</span>
                            <span className="num">{row.count}</span>
                          </li>
                        ))}
                    </ul>
                    {/* ⚠️ 0건인 유형을 통째로 숨기면 「반대가 없었다」가
                        안 보입니다. 줄로 세우면 시끄러우니 한 줄로. */}
                    {typeCounts(tally.data.labels).some((row) => row.count === 0) && (
                      <p className="t12 muted">
                        없던 것 —{' '}
                        {typeCounts(tally.data.labels)
                          .filter((row) => row.count === 0)
                          .map((row) => row.label)
                          .join(' · ')}
                      </p>
                    )}
                  </Disclosure>
                )}
                {/* ⭐ **누가 얼마나 말했나** (정의서 §9 `AI-AUDIO-005`) — 결함 352.

                    ⚠️ **이 구역이 이 제품에서 제일 위험합니다.** 정의서의
                    예시가 내림차순 목록, 곧 리더보드입니다. 그래서:
                    ① 다시 정렬하지 않습니다(서버가 이름 순으로 줍니다)
                    ② 막대를 안 그립니다 ③ 기여도가 아니라고 화면이 말합니다.
                    판단은 전부 `@lib/review/speaking.ts`. */}
                {speaking.data !== undefined && (
                  <Disclosure summary="누가 얼마나 말했나">
                    {/* ⚠️ 이 한 줄이 빠지면 사람은 이 숫자를 성적으로 읽습니다. */}
                    {/* ⚠️ `plainText` 를 거칩니다 — `SHARE_NOTE` 는 마크다운이라
                        그냥 그리면 **별표가 그대로** 나갑니다. 렌더해서
                        잡았습니다(이 저장소가 이미 한 번 당한 것). */}
                    <p className="t12 muted">{plainText(SHARE_NOTE)}</p>
                    {notMeasurableText(speaking.data, meeting.data?.status) !== null ? (
                      /* 빈 칸으로 두지 않습니다 — 「고장」으로 읽힙니다. */
                      <p className="t12 muted">{notMeasurableText(speaking.data, meeting.data?.status)}</p>
                    ) : (
                      <>
                        <ul className="tally">
                          {inGivenOrder(speaking.data.shares).map((row) => (
                            <li key={row.user_id}>
                              <span>{row.name}</span>
                              <span className="num">{shareText(row)}</span>
                            </li>
                          ))}
                        </ul>
                        {/* ⚠️ 누가인지 안 적고, 나무라지도 않습니다. */}
                        {skewText(speaking.data) !== null && (
                          <p className="t12 muted">{skewText(speaking.data)}</p>
                        )}
                      </>
                    )}
                  </Disclosure>
                )}
              </>
            )}
            {tally.data !== undefined && tally.data.total > 0 && rows.length > 0 && (
              <div className="tf-intent-filters" role="group" aria-label="발언 유형 필터">
                <button
                  type="button"
                  className={`kboard-filter-chip${intentFilter === null ? ' is-active' : ''}`}
                  aria-pressed={intentFilter === null}
                  onClick={() => setIntentFilter(null)}
                >
                  전체 ({rows.length})
                </button>
                {typeCounts(tally.data.labels)
                  .filter((row) => row.count > 0)
                  .map((row) => (
                    <button
                      key={row.type}
                      type="button"
                      className={`kboard-filter-chip${intentFilter === row.type ? ' is-active' : ''}`}
                      aria-pressed={intentFilter === row.type}
                      onClick={() => setIntentFilter((cur) => (cur === row.type ? null : row.type))}
                    >
                      {row.label} ({row.count})
                    </button>
                  ))}
              </div>
            )}
            {note !== null && (
              <p className="notice">
                소리 없음
                <Why about="이 회의의 소리" lines={[note]} />
              </p>
            )}
            {reassignError !== null && <Problem>{reassignError}</Problem>}
            {audioError !== null && <Problem>{audioError}</Problem>}
            {candNote !== null && (
              <p className="status-ok" role="status" style={{ marginBottom: 'var(--sp-3)' }}>
                {candNote}
              </p>
            )}
            {rows.length === 0 && <div className="empty">{emptyTimelineNote(meeting.data?.status)}</div>}
            {rows.length > 0 && visibleRows.length === 0 && (
              <div className="empty">
                선택한 유형에 해당하는 발언이 없습니다.{' '}
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  onClick={() => setIntentFilter(null)}
                >
                  필터 초기화
                </button>
              </div>
            )}
            {visibleRows.map((row, i) => {
              if (row.kind === 'finding') {
                return (
                  <div className="tlrow" key={`f-${i}`}>
                    <span className="tlrow__at num">{row.view.at ?? ''}</span>
                    <div>
                      <span className="tlrow__who">
                        {row.view.title}
                        {row.view.what !== null && ` — ${row.view.what}`}
                      </span>
                      {row.view.why !== null && (
                        <span className="tlrow__why">{row.view.why}</span>
                      )}
                      {row.view.evidence.length > 0 && (
                        <EvidenceChips ids={row.view.evidence} onOpen={jumpToUtterance} />
                      )}
                    </div>
                    <span />
                  </div>
                );
              }
              const rawUtt = utteranceById.get(row.view.id);
              const anonLabel = rawUtt?.speaker_label ?? null;
              const rowActive =
                editingSpeakerUtteranceId === row.view.id ||
                candidateUtteranceId === row.view.id ||
                playingId === row.view.id;
              return (
                <div
                  className={[
                    'tlrow',
                    evidenceIds.has(row.view.id) ? 'tlrow--evidence' : '',
                    selectedEvidence.has(row.view.id) ? 'tlrow--focus' : '',
                    deepLinkUtteranceId === row.view.id ? 'tlrow--deeplink' : '',
                    rowActive ? 'tlrow--active' : '',
                  ]
                    .filter(Boolean)
                    .join(' ')}
                  key={row.view.id}
                  ref={(el) => {
                    if (el) rowRefs.current.set(row.view.id, el);
                    else rowRefs.current.delete(row.view.id);
                  }}
                >
                  <span className="tlrow__at num">{row.view.at ?? ''}</span>
                  <div>
                    <span className="tlrow__who">
                      <span
                        className={
                          anonLabel && rawUtt?.speaker_id == null
                            ? 'tf-speaker-pill tf-speaker-pill--anon'
                            : 'tf-speaker-pill'
                        }
                      >
                        {row.view.speaker}
                      </span>
                      {anonLabel && rawUtt?.speaker_id == null && (
                        <span className="t11 muted" style={{ marginLeft: '4px' }}>
                          (이름 미확인)
                        </span>
                      )}
                      {row.view.type !== null && ` · ${row.view.type}`}
                      {row.view.overlap && ' · 동시 발언'}
                    </span>
                    {editingSpeakerUtteranceId === row.view.id && (
                      <div className="tlrow__speaker-edit">
                        <Picker
                          ariaLabel="발언자 선택"
                          emptyLabel={anonLabel ?? '발언자 미확정'}
                          value={(() => {
                            if (rawUtt?.speaker_id != null) return String(rawUtt.speaker_id);
                            const byName = members.find((m) => m.name === row.view.speaker);
                            return byName !== undefined ? String(byName.user_id) : null;
                          })()}
                          options={members.map((m) => ({
                            value: String(m.user_id),
                            label: labelInList(m, members),
                          }))}
                          onChange={(val) => {
                            const newSpeakerId = val === null ? null : Number(val);
                            utteranceMutations.reassignSpeaker.mutate(
                              {
                                utteranceId: row.view.id,
                                speakerId: newSpeakerId,
                                applyToLabel: anonLabel !== null,
                              },
                              {
                                onError: (error) => {
                                  setReassignError(
                                    describeActionFailure(
                                      '발언자 변경',
                                      error instanceof ApiError ? error.status : null,
                                      error instanceof ApiError ? error.detail : null,
                                    ),
                                  );
                                },
                                onSuccess: () => setReassignError(null),
                                onSettled: () => setEditingSpeakerUtteranceId(null),
                              },
                            );
                          }}
                        />
                        {anonLabel !== null && (
                          <span className="t11 muted">
                            {anonLabel} 발언 전체에 적용
                          </span>
                        )}
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          onClick={() => setEditingSpeakerUtteranceId(null)}
                        >
                          취소
                        </button>
                      </div>
                    )}
                    <p className="tlrow__text">{row.view.text}</p>
                    {row.view.speakerNote !== null && (
                      <span className="t12 crow__flags">{row.view.speakerNote}</span>
                    )}
                    <div className="tlrow__acts">
                      {hasAudio && row.clip !== null && (
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          onClick={() => playClip(row.view.id)}
                        >
                          <span aria-hidden="true">
                            {playingId === row.view.id && !audioPaused ? '⏸' : '▶'}
                          </span>{' '}
                          {playingId === row.view.id && !audioPaused
                            ? '일시정지'
                            : playingId === row.view.id
                              ? '이어 듣기'
                              : '듣기'}
                        </button>
                      )}
                      {editingSpeakerUtteranceId !== row.view.id && (
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          title="발언자 변경"
                          aria-label={`발언 #${row.view.id} 발언자 변경`}
                          onClick={() => setEditingSpeakerUtteranceId(row.view.id)}
                        >
                          발언자 지정
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        aria-expanded={candidateUtteranceId === row.view.id}
                        onClick={() => {
                          if (candidateUtteranceId === row.view.id) {
                            setCandidateUtteranceId(null);
                            setCandError(null);
                            return;
                          }
                          setCandidateUtteranceId(row.view.id);
                          setCandTitle(row.view.text.slice(0, 80));
                          const matchedMember =
                            rawUtt?.speaker_id != null
                              ? members.find((m) => m.user_id === rawUtt.speaker_id)
                              : members.find((m) => m.name === row.view.speaker);
                          setCandAssigneeId(
                            matchedMember !== undefined ? String(matchedMember.user_id) : null,
                          );
                          setCandDeadline('');
                          setCandError(null);
                          setCandNote(null);
                        }}
                      >
                        {candidateUtteranceId === row.view.id ? '입력 닫기' : '+ 업무 후보'}
                      </button>
                    </div>
                    {candidateUtteranceId === row.view.id && (
                      <form
                        className="tlrow__cand-form"
                        onSubmit={(e) => {
                          e.preventDefault();
                          const trimmed = candTitle.trim();
                          if (!trimmed) {
                            setCandError('업무 제목을 입력하세요');
                            return;
                          }
                          if (createCandidate.isPending) return;
                          setCandError(null);
                          createCandidate.mutate(
                            {
                              title: trimmed,
                              source_utterance_id: row.view.id,
                              assignee_id: candAssigneeId !== null ? Number(candAssigneeId) : null,
                              deadline: candDeadline || null,
                            },
                            {
                              onSuccess: (created) => {
                                setCandidateUtteranceId(null);
                                setSelectedId(created.id);
                                setMobileTab('candidates');
                                setCandNote(`후보 ${withJosa(created.title, '을를')} 추가했습니다. 검토 후 '검토 끝내기'로 칸반에 등록하세요.`);
                                requestAnimationFrame(() => {
                                  document.getElementById(`cand-${created.id}`)?.scrollIntoView({
                                    behavior: reduceMotion ? 'auto' : 'smooth',
                                    block: 'center',
                                  });
                                });
                              },
                              onError: (error) => {
                                setCandError(
                                  describeActionFailure(
                                    '업무 후보 추가',
                                    error instanceof ApiError ? error.status : null,
                                    error instanceof ApiError ? error.detail : null,
                                  ),
                                );
                              },
                            },
                          );
                        }}
                      >
                        <input
                          type="text"
                          className="input"
                          value={candTitle}
                          onChange={(e) => setCandTitle(e.target.value)}
                          placeholder="후보 업무 제목"
                          aria-label={`발언 #${row.view.id} 업무 후보 제목`}
                        />
                        <div className="tlrow__cand-row">
                          <div style={{ minWidth: '140px', flex: '1 1 140px' }}>
                            <Picker
                              value={candAssigneeId}
                              onChange={setCandAssigneeId}
                              options={members.map((m) => ({
                                value: String(m.user_id),
                                label: labelInList(m, members),
                              }))}
                              emptyLabel="담당자 미지정"
                              ariaLabel={`발언 #${row.view.id} 후보 담당자`}
                            />
                          </div>
                          <div style={{ minWidth: '140px', flex: '1 1 140px' }}>
                            <DatePicker
                              value={candDeadline || null}
                              onChange={(next) => setCandDeadline(next ?? '')}
                              ariaLabel={`발언 #${row.view.id} 후보 마감`}
                            />
                          </div>
                        </div>
                        {candError !== null && <Problem inline>{candError}</Problem>}
                        <div className="tlrow__cand-row">
                          <button type="submit" className="btn btn--primary btn--sm" disabled={createCandidate.isPending}>
                            {createCandidate.isPending ? '추가 중…' : '후보에 추가'}
                          </button>
                          <button
                            type="button"
                            className="btn btn--ghost btn--sm"
                            onClick={() => {
                              setCandidateUtteranceId(null);
                              setCandError(null);
                            }}
                          >
                            취소
                          </button>
                        </div>
                      </form>
                    )}
                  </div>
                  <span className="tlrow__dot" aria-hidden="true" />
                </div>
              );
            })}
          </div>
        </section>

        {/* 중 — 후보. 주 작업. */}
        <section
          id="review-panel-candidates"
          className={`pane pane--candidates${mobileTab !== 'candidates' ? ' tf-mobile-pane-hidden' : ''}`}
          aria-label="업무 후보"
        >
          <div className="pane__head">
            <h2 className="pane__title">후보</h2>
            <span className="pane__count">검토 필요 {lanes.pending}</span>
            {lanes.all > 0 && (
              <span className="pane__count">등록 {lanes.approve} · 거절 {lanes.reject}</span>
            )}
            {lanes.pending > 0 && (
              <div className="tf-review-batch-acts">
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  onClick={batchApproveReady}
                  title="담당자와 마감이 채워진 후보를 일괄 승인 표시합니다"
                >
                  준비된 후보 일괄 등록
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => void batchRejectRemaining()}
                  title="아직 결정하지 않은 후보를 모두 거절 표시합니다"
                >
                  남은 후보 일괄 거절
                </button>
              </div>
            )}
          </div>
          <div className="pane__body" ref={listRef} onKeyDown={onListKeyDown}>
            {membersQuery.isError && (
              <Problem>
                <span>
                  {describeLoadFailure(
                    '팀원 목록',
                    membersQuery.error instanceof ApiError ? membersQuery.error.status : null,
                  )}
                </span>{' '}
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => void membersQuery.refetch()}
                >
                  다시 시도
                </button>
              </Problem>
            )}
            {candidates.length > 0 && !noticeDismissed && (
              <div className="notice tf-review-notice">
                <span>
                  등록·거절은 선택 표시입니다. 모두 정한 뒤 ‘검토 끝내기’를 눌러야 반영됩니다.
                </span>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  aria-label="안내 닫기"
                  onClick={() => {
                    setNoticeDismissed(true);
                    try {
                      window.sessionStorage.setItem('tf_review_notice_dismissed', '1');
                    } catch {
                      /* ignore */
                    }
                  }}
                >
                  <span aria-hidden="true">✕</span>
                </button>
              </div>
            )}
            {lastBatchRejectIds.length > 0 && (
              <div className="notice tf-review-notice" role="status">
                <span>후보 {lastBatchRejectIds.length}건을 일괄 거절 표시했습니다.</span>
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  onClick={undoBatchReject}
                >
                  되돌리기
                </button>
              </div>
            )}
            {submitNote !== null && (
              <p className="notice" role="status">
                {submitNote}
              </p>
            )}
            {submitFailures.length > 0 && (
              <Problem>
                일부 후보를 처리하지 못했습니다 — {submitFailures.join(' · ')}
              </Problem>
            )}
            {candidates.length === 0 && !candidatesQuery.isPending && (
              <div className="empty">
                {phase.emptyNote}
                {/* ⚠️ **간 곳을 알려 줍니다** (결함 232). 업무 셋이 칸반으로
                    갔는데 이 화면 어디에도 그 말이 없었습니다 — 실패 ③. */}
                {phase.go !== null &&
                  (phase.go.screen !== 'kanban' || meeting.data !== undefined) && (
                    <>
                      {' '}
                      <Link
                        className="empty__go"
                        to={
                          phase.go.screen === 'kanban'
                            ? `/project/${meeting.data!.project_id}/kanban`
                            : `/meeting/${meetingId}/lobby`
                        }
                      >
                        {phase.go.label}
                      </Link>
                    </>
                  )}
              </div>
            )}
            {candidates.map((candidate) => {
              const draft = drafts.get(candidate.id) ?? emptyDraft();
              const lane = reviewLane(candidate, draft);
              const blockers = approvalBlockers(candidate, draft, context);
              const noEvidence = candidate.evidence_utterance_ids.length === 0;
              const blocked = blockers.length > 0;
              // 문장 셋이 하던 말을 칩 셋이 합니다. 근거는 영구 조건이라
              // 못 채우면 이 후보는 등록될 수 없습니다 (불변식).
              //
              // ⚠️ **칩을 여기서 따로 만들지 않습니다** (결함 193). 예전에는
              //    "비었나" 만 봤는데 승인을 막는 쪽은 **마감이 과거인 것도**
              //    막습니다. 그래서 지난 날짜를 고르면 칩은 전부 `●` 이고
              //    툴팁은 "등록할 수 있습니다" 인데 버튼은 안 눌렸습니다.
              //    막는 목록에서 파생시키면 갈라질 수 없습니다.
              const conditions: Condition[] = approvalConditions(candidate, draft, context);

              // ⚡ 발언자 또는 언급된 팀원 원클릭 자동 배정 감지 (PERF-008: O(1) Map lookup)
              const currentAssignee = effectiveAssignee(candidate, draft);
              const evId = candidate.evidence_utterance_ids[0];
              const evUtterance = evId !== undefined ? utteranceById.get(evId) : undefined;
              const speakerMember = evUtterance?.speaker_id != null ? members.find((m) => m.user_id === evUtterance.speaker_id) : undefined;
              const hintMember = candidate.assignee_hint
                ? members.find((m) => m.name.includes(candidate.assignee_hint!) || candidate.assignee_hint!.includes(m.name))
                : undefined;
              const suggestedMember = hintMember ?? speakerMember;

              return (
                <article
                  key={candidate.id}
                  id={`cand-${candidate.id}`}
                  className={`cand${candidate.id === selectedId ? ' cand--selected' : ''}`}
                  onClick={() => select(candidate)}
                  onFocus={() => setSelectedId(candidate.id)}
                  aria-current={candidate.id === selectedId ? 'true' : undefined}
                >
                  <div className="cand__head">
                    <span className="cand__source">
                      {candidate.confidence >= 0.999 && (candidate.warnings?.length ?? 0) === 0
                        ? '직접 추가 · 후보'
                        : 'AI 초안'}
                    </span>
                    {lane === 'approve' && <span className="cand__state cand__state--approve">등록 표시됨</span>}
                    {lane === 'reject' && <span className="cand__state cand__state--reject">거절 표시됨</span>}
                    <span className="cand__conf">
                      {confidenceReading(candidate.confidence)}
                      <Why
                        about={attentionAbout(candidate)}
                        lines={attentionReasons(candidate, {
                          assignee_id: currentAssignee,
                          deadline: effectiveDeadline(candidate, draft),
                        })}
                      />
                    </span>
                  </div>
                  <h3 className="cand__title">{effectiveTitle(candidate, draft)}</h3>
                  {noEvidence ? (
                    <div className="cand__chips">
                      <span className="chip chip--unknown">
                        <span aria-hidden="true">⚠</span> 근거 없음 — 등록할 수 없습니다
                      </span>
                    </div>
                  ) : (
                    <EvidenceChips
                      ids={candidate.evidence_utterance_ids}
                      onOpen={(id) => {
                        select(candidate);
                        setEvidenceDrawerOpen(true);
                        setMobileTab('evidence');
                        requestAnimationFrame(() => {
                          rowRefs.current.get(id)?.scrollIntoView({
                            behavior: reduceMotion ? 'auto' : 'smooth',
                            block: 'center',
                          });
                        });
                      }}
                    />
                  )}
                  {/* 점선 아래 — 여기부터 사람의 몫 */}
                  <hr className="cand__divider" />
                  <div
                    className="cand__controls"
                    id={`cand-fields-${candidate.id}`}
                    onClick={(e) => e.stopPropagation()}
                  >
                    <label className="field" id={`cand-title-${candidate.id}`} style={{ gridColumn: '1 / -1' }}>
                      <span className="field__label">업무 제목 수정</span>
                      <input
                        type="text"
                        className="input"
                        style={{
                          width: '100%',
                          padding: '4px 8px',
                          fontSize: '13px',
                          border: '1px solid var(--c-line)',
                          borderRadius: 'var(--r-sm)',
                          background: 'var(--c-surface)',
                          color: 'var(--c-ink)',
                        }}
                        value={draft.titleOverride ?? candidate.title}
                        onChange={(e) => update(candidate.id, { titleOverride: e.target.value })}
                        placeholder="업무 제목을 수정할 수 있습니다"
                        aria-label={`${candidate.title} — 업무 제목`}
                      />
                    </label>
                    <div className="field" id={`cand-assignee-${candidate.id}`}>
                      <span className="field__label">
                        담당자
                        {candidate.assignee_id === null && candidate.assignee_hint && (
                          <> — 회의에서는 “{candidate.assignee_hint}”</>
                        )}
                      </span>
                      <Picker
                        value={
                          effectiveAssignee(candidate, draft) === null
                            ? null
                            : String(effectiveAssignee(candidate, draft))
                        }
                        onChange={(next) =>
                          update(candidate.id, {
                            assigneeOverride: next === null ? null : Number(next),
                          })
                        }
                        options={members.map((m) => ({
                          value: String(m.user_id),
                          label: labelInList(m, members),
                        }))}
                        emptyLabel="미지정"
                        ariaLabel={`${candidate.title} — 담당자`}
                      />
                      {suggestedMember && currentAssignee !== suggestedMember.user_id && (
                        <div className="cand__suggest-row">
                          <button
                            type="button"
                            className="btn btn--secondary btn--sm cand__suggest-btn"
                            onClick={(e) => {
                              e.preventDefault();
                              e.stopPropagation();
                              update(candidate.id, { assigneeOverride: suggestedMember.user_id });
                            }}
                            title={`회의 발언자(${suggestedMember.name} 님)로 즉시 지정합니다`}
                          >
                            <span aria-hidden="true">⚡</span> 발언자{' '}
                            {withJosa(suggestedMember.name, '으로로')} 배정
                          </button>
                        </div>
                      )}
                      {suggestedMember && currentAssignee === suggestedMember.user_id && (
                        <div className="cand__suggest-row">
                          <span className="dc-badge dc-badge--ok" style={{ fontSize: '11px', padding: '1px 6px' }}>
                            <span aria-hidden="true">✓</span> 발언자({suggestedMember.name}) 배정됨
                          </span>
                        </div>
                      )}
                    </div>
                    <label className="field" id={`cand-deadline-${candidate.id}`}>
                      <span className="field__label">마감</span>
                      <DatePicker
                        value={effectiveDeadline(candidate, draft)}
                        onChange={(next) => update(candidate.id, { deadlineOverride: next })}
                        ariaLabel={`${candidate.title} — 마감`}
                      />
                    </label>
                    <label className="field" style={{ gridColumn: '1 / -1' }}>
                      <span className="field__label">검토 메모 (선택)</span>
                      <input
                        type="text"
                        className="input"
                        value={draft.note ?? ''}
                        onChange={(e) => update(candidate.id, { note: e.target.value })}
                        placeholder="수정·거절 이유가 있으면 적어 두세요"
                        aria-label={`${candidate.title} — 검토 메모`}
                      />
                    </label>
                  </div>
                  <div className="cand__actions" onClick={(e) => e.stopPropagation()}>
                    <button
                      type="button"
                      className={`btn btn--primary btn--sm${blocked ? ' btn--unmet' : ''}`}
                      aria-disabled={blocked}
                      aria-describedby={blocked ? `conds-${candidate.id}` : undefined}
                      title={blocked ? describeConditions(conditions) : undefined}
                      onClick={() => {
                        if (blocked) {
                          const gap = firstApprovalGap(blockers);
                          if (gap !== null) {
                            document
                              .getElementById(`cand-${gap}-${candidate.id}`)
                              ?.querySelector<HTMLElement>(
                                '[role="combobox"], .picker__trigger, input, select, button',
                              )
                              ?.focus();
                          }
                          return;
                        }
                        update(candidate.id, { decision: 'approve' });
                      }}
                      aria-pressed={decisionPressed(draft, 'approve')}
                    >
                      등록
                    </button>
                    {canUndoDecision(candidate, draft) && (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        onClick={() => update(candidate.id, { decision: 'pending' })}
                      >
                        되돌리기
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => update(candidate.id, { decision: 'reject' })}
                      aria-pressed={decisionPressed(draft, 'reject')}
                    >
                      거절
                    </button>
                    {!noEvidence && (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        onClick={() => {
                          select(candidate);
                          setEvidenceDrawerOpen(true);
                          setMobileTab('evidence');
                        }}
                      >
                        근거 보기
                      </button>
                    )}
                    {lane === 'pending' && (
                      <Conditions items={conditions} id={`conds-${candidate.id}`} />
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        </section>

        {/* 우 — 선택된 후보의 근거 드로어 (기본 닫힘 → 2열 여유 레이아웃, 칩·근거 보기 클릭 시 열림) */}
        <section
          id="review-panel-evidence"
          className={`pane pane--evidence tf-review-evidence${evidenceDrawerOpen ? ' is-open' : ''}${mobileTab !== 'evidence' ? ' tf-mobile-pane-hidden' : ''}`}
          aria-label="근거"
        >
          <div className="pane__head">
            <h2 className="pane__title">근거</h2>
            {selected !== null && (
              <span className="pane__count">{selected.evidence_utterance_ids.length}건</span>
            )}
            <button
              type="button"
              className="btn btn--ghost btn--sm tf-evidence-close"
              style={{ marginLeft: 'auto' }}
              aria-label="근거 패널 닫기"
              onClick={() => setEvidenceDrawerOpen(false)}
            >
              <span aria-hidden="true">✕</span>
            </button>
          </div>
          <div className="pane__body">
            {selected === null ? (
              <div className="empty">후보를 선택하면 근거 발언이 표시됩니다.</div>
            ) : (
              (() => {
                const asked = selected.evidence_utterance_ids;
                // 이 회의의 발언을 화면 순서대로. 근거 창을 뜰 바탕입니다.
                const byId = new Map(
                  rows.flatMap((row) => (row.kind === 'utterance' ? [[row.view.id, row.view] as const] : [])),
                );
                const missing = missingNote(
                  asked,
                  [...byId.keys()].filter((id) => selectedEvidence.has(id)).map((id) => ({ id }) as never),
                );
                if (![...byId.keys()].some((id) => selectedEvidence.has(id))) {
                  return <div className="empty">{emptyEvidenceNote(asked)}</div>;
                }
                const picks = withContext([...byId.keys()], asked, 2);
                return (
                  <>
                    {picks.map((pick) => {
                      const view = byId.get(pick.id);
                      if (view === undefined) return null;
                      return (
                        <div
                          className={`evrow${pick.isEvidence ? ' evrow--cited' : ' evrow--around'}`}
                          key={view.id}
                        >
                          <div className="evrow__meta">
                            <span className="num">발언 #{view.id}</span>
                            {view.at !== null && <span className="num">{view.at}</span>}
                            <span>
                              {view.speaker}
                              {view.type !== null && ` · ${view.type}`}
                            </span>
                          </div>
                          <p className="evrow__text">“{view.text}”</p>
                          {pick.isEvidence && view.speakerNote !== null && (
                            <p className="evrow__note">{view.speakerNote}</p>
                          )}
                          <div className="tf-row-actions" style={{ marginTop: 'var(--sp-2)' }}>
                            {hasAudio && clipByUtterance.has(view.id) && (
                              <button
                                type="button"
                                className="btn btn--ghost btn--sm"
                                onClick={() => playClip(view.id)}
                              >
                                <span aria-hidden="true">
                                  {playingId === view.id && !audioPaused ? '⏸' : '▶'}
                                </span>{' '}
                                {playingId === view.id && !audioPaused
                                  ? '일시정지'
                                  : playingId === view.id
                                    ? '이어 듣기'
                                    : '듣기'}
                              </button>
                            )}
                            <button
                              type="button"
                              className="btn btn--ghost btn--sm"
                              onClick={() => jumpToUtterance(view.id)}
                            >
                              대화록에서 보기
                            </button>
                          </div>
                        </div>
                      );
                    })}
                    {missing !== null && <p className="notice">{missing}</p>}
                  </>
                );
              })()
            )}
          </div>
        </section>
        </>
        )}
      </div>
    </AppShell>
  );
}
