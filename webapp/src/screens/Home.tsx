import * as Dialog from '@radix-ui/react-dialog';
import { useEffect, useMemo, useRef, useState, type MouseEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { AppShell, triggerInstantCall } from '../components/AppShell.tsx';
import { TrackRibbon } from '../components/TrackRibbon.tsx';
import { StatusChip } from '../components/StatusChip.tsx';
import { Why } from '../components/Why.tsx';
import {
  useChannels,
  useCreateProject,
  useJoinProject,
  useMeetings,
  usePreMeetingBrief,
  useProjects,
  useSettingsMutations,
  useAnalytics,
} from '../api/hooks.ts';
import { PreMeetingBriefCard } from '../components/PreMeetingBriefCard.tsx';
import { ApiError } from '../api/client.ts';
import type { MeetingSummary } from '../api/types.ts';
import {
  coverageReading,
  describeCoverageRibbon,
  emphasisFor,
  emptyProjectsMessage,
  hasLane,
  homeProject,
  nextStepFor,
  requestedProjectId,
  sectionMeetings,
  describeMeetingWhen,
} from '@lib/home/next.ts';
import {
  progressText,
  overdueText,
  PROGRESS_NOTE,
  LOAD_NOTE,
  NOTHING_FOUND,
  signalViews,
  type Analytics,
} from '@lib/analytics/view.ts';
import {
  allQuiet,
  notMeasurableText,
  QUIET_TEXT,
  TRENDS_NOTE,
  trendLine,
} from '@lib/analytics/trends.ts';
import { codeProblem, normalizeCode, titleProblem } from '@lib/project/setup.ts';
import { appSecondaryHref } from '@lib/nav/links.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';
import { meetingLabel } from '@lib/ui/naming.ts';
import { plainText } from '@lib/ui/plain.ts';
import { Problem } from '../components/Problem.tsx';

function spaHref(href: string, projectId: number): string {
  const meeting = /meeting=(\d+)/.exec(href)?.[1];
  if (href.startsWith('/lobby.html') && meeting) return `/meeting/${meeting}/lobby`;
  if (href.startsWith('/review.html') && meeting) return `/meeting/${meeting}/review`;
  if (href.startsWith('/kanban.html')) return `/project/${projectId}/kanban`;
  return '/';
}

function MeetingRow({
  meeting,
  projectId,
  waiting,
}: {
  meeting: MeetingSummary;
  projectId: number;
  waiting: boolean;
}) {
  const step = nextStepFor({ ...meeting, title: meeting.title }, projectId);
  const coverage = meeting.coverage;
  const label = meetingLabel(meeting.title, meeting.meeting_id);
  const titleDest =
    meeting.status === 'needs_review' || meeting.status === 'confirmed'
      ? `/meeting/${meeting.meeting_id}/review`
      : `/meeting/${meeting.meeting_id}/lobby`;

  return (
    <div className={`mrow${waiting ? ' mrow--waiting' : ''}`}>
      <span className="mrow__status">
        <StatusChip status={meeting.status} />
      </span>
      <span className="mrow__title">
        <Link to={titleDest}>{label}</Link>
      </span>
      <span className="mrow__date num">{describeMeetingWhen(meeting)}</span>
      <span className="mrow__ribbon">
        {hasLane(coverage) && (
          <TrackRibbon
            size="md"
            segments={[
              { start: 0, end: coverage as number, kind: 'known' },
              { start: coverage as number, end: 1, kind: 'unknown' },
            ]}
            label={describeCoverageRibbon(label, coverage as number)}
          />
        )}
      </span>
      <span className="mrow__cov num">
        {hasLane(coverage) ? coverageReading(coverage as number) : ''}
      </span>
      <span className="mrow__action">
        {meeting.status === 'confirmed' && (
          <Link className="btn btn--sm btn--ghost" to={`/meeting/${meeting.meeting_id}/lobby`}>
            대기실
          </Link>
        )}
        {step.href !== null ? (
          <Link
            className={`btn btn--sm btn--${emphasisFor(step, waiting)}`}
            to={spaHref(step.href, projectId)}
          >
            {step.label}
          </Link>
        ) : (
          <span className="mrow__none">—</span>
        )}
        <Why
          about={`${label} — 다음에 할 일`}
          lines={[step.reason]}
          countsAs="안내"
        />
      </span>
    </div>
  );
}

/** 프로젝트 현황 판 — 장황한 설명문은 `?` 팝오버와 접힘 메뉴로 숨기고 핵심 지표만 깔끔한 카드로 표시 */
function ProjectHealthPane({
  projectId,
  analytics,
  isError,
  errorStatus,
  onRetry,
}: {
  projectId: number;
  analytics?: Analytics;
  isError?: boolean;
  errorStatus?: number | null;
  onRetry?: () => void;
}) {
  const [mobileOpen, setMobileOpen] = useState(false);

  if (isError) {
    return (
      <section className="pane pane--evidence tf-health-pane" aria-label="프로젝트 현황">
        <div className="pane__head">
          <h2 className="pane__title">프로젝트 요약</h2>
        </div>
        <div className="pane__body">
          <Problem>
            <span>{describeLoadFailure('프로젝트 현황', errorStatus ?? null)}</span>{' '}
            {onRetry && (
              <button type="button" className="btn btn--ghost btn--sm" onClick={onRetry}>
                다시 시도
              </button>
            )}
          </Problem>
        </div>
      </section>
    );
  }
  if (!analytics) {
    return (
      <section className="pane pane--evidence tf-health-pane" aria-label="프로젝트 현황" aria-busy="true">
        <div className="pane__head">
          <h2 className="pane__title">프로젝트 요약</h2>
        </div>
        <div className="pane__body tf-health-body">
          <div className="tf-health-card">
            <span className="t12 muted">현황을 불러오는 중…</span>
          </div>
        </div>
      </section>
    );
  }
  const views = signalViews(analytics.signals);
  const late = overdueText(analytics.progress);

  return (
    <section
      className={`pane pane--evidence tf-health-pane${mobileOpen ? ' is-mobile-open' : ''}`}
      aria-label="프로젝트 현황"
    >
      <div className="pane__head">
        <h2 className="pane__title">프로젝트 요약</h2>
        {analytics.progress.total > 0 && (
          <span className="pane__hint num">
            {analytics.progress.finished}/{analytics.progress.total}
          </span>
        )}
        <button
          type="button"
          className="btn btn--ghost btn--sm tf-health-mobile-toggle"
          aria-expanded={mobileOpen}
          onClick={() => setMobileOpen((prev) => !prev)}
        >
          {mobileOpen ? '접기' : '펼치기'}
        </button>
      </div>
      <div className="pane__body tf-health-body">
        {/* 1. 업무 진행률 카드 */}
        <div className="tf-health-card">
          <div className="tf-health-card__hdr">
            <h3 className="tf-health-card__title">업무 진행률</h3>
            <Why
              about="업무 진행률 집계 기준"
              lines={[PROGRESS_NOTE, progressText(analytics.progress)]}
              countsAs="안내"
            />
          </div>
          <div
            className={
              analytics.progress.total > 0
                ? 'tf-health-card__metric num'
                : 'tf-health-card__metric t13 muted'
            }
          >
            {analytics.progress.total > 0 ? progressText(analytics.progress) : '업무 없음'}
          </div>
          {late !== null && (
            <Link
              to={`/project/${projectId}/kanban?filter=overdue`}
              className="tf-late-pill tf-late-pill--link"
              title="마감이 지난 업무만 모아 칸반에서 확인합니다"
            >
              <span aria-hidden="true">⚠</span> {late} <span aria-hidden="true">→</span>
            </Link>
          )}
        </div>

        {/* 2. 담당 업무 현황 (2열 컴팩트 그리드) */}
        <div className="tf-health-card">
          <div className="tf-health-card__hdr">
            <h3 className="tf-health-card__title">담당 중인 업무</h3>
            <Why about="담당 업무 수 안내" lines={[plainText(LOAD_NOTE)]} countsAs="안내" />
          </div>
          <ul className="tf-load-grid">
            {analytics.load.map((row) => {
              const href =
                row.user_id !== null
                  ? `/project/${projectId}/kanban?assignee=${row.user_id}`
                  : `/project/${projectId}/kanban?filter=unassigned`;
              return (
                <li key={row.user_id ?? 'none'} className="tf-load-chip">
                  <Link
                    to={href}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      width: '100%',
                      color: 'inherit',
                      textDecoration: 'none',
                      gap: '6px',
                    }}
                  >
                    <span className="tf-load-chip__name">{row.name}</span>
                    <span className="tf-load-chip__val num">{row.open_tasks}건</span>
                  </Link>
                </li>
              );
            })}
          </ul>
        </div>

        {/* 3. 살펴볼 점 */}
        <div className="tf-health-card">
          <div className="tf-health-card__hdr">
            <h3 className="tf-health-card__title">살펴볼 점</h3>
            <Why
              about="신호 안내"
              lines={[
                views.length === 0
                  ? NOTHING_FOUND
                  : '활동 기록에서 자동으로 짚어낸 항목입니다. 실제 조치 여부는 팀이 결정하세요.',
              ]}
              countsAs="안내"
            />
          </div>
          {views.length === 0 ? (
            <p className="t12 muted" style={{ margin: 0 }}>특이 사항 없음</p>
          ) : (
            <ul className="tf-signal-list">
              {views.map((v) => (
                <li key={v.kind} className="tf-signal-item">
                  <div className="tf-signal-item__title">{v.title}</div>
                  {v.reason !== null && (
                    <div className="tf-signal-item__reason">{v.reason}</div>
                  )}
                  {v.taskIds.length > 0 && (
                    <div className="tf-signal-item__links">
                      {v.taskIds.slice(0, 5).map((tid) => (
                        <Link
                          key={tid}
                          className="chip chip--evidence"
                          to={`/project/${projectId}/kanban?task=${tid}`}
                        >
                          #{tid}
                        </Link>
                      ))}
                      {v.taskIds.length > 5 && (
                        <span className="t12 muted">+{v.taskIds.length - 5}</span>
                      )}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>

        {/* 4. 회의 품질 추세 (기본 접힘 처리 — button 을 summary 안에 중첩하지 않습니다) */}
        <details className="disc tf-trend-disc">
          <summary>회의 추세</summary>
          <div className="disc__body">
            <div className="tf-health-card__hdr" style={{ marginBottom: 'var(--sp-2)' }}>
              <span className="t12 muted">회의 품질 변화 기준</span>
              <Why about="회의 추세 비교 방식" lines={[TRENDS_NOTE]} countsAs="안내" />
            </div>
            {!analytics.meeting_trends.measurable ? (
              <p className="t12 gap">{notMeasurableText(analytics.meeting_trends)}</p>
            ) : allQuiet(analytics.meeting_trends.kinds) ? (
              <p className="t12 muted">{QUIET_TEXT}</p>
            ) : (
              <ul className="tf-trend-list">
                {analytics.meeting_trends.kinds.map((kind) => (
                  <li key={kind.kind} className="tf-trend-item">
                    {trendLine(kind)}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </details>

        <div className="tf-health-card tf-health-card--row">
          <h3 className="tf-health-card__title">보고서</h3>
          <Link className="btn btn--secondary btn--sm" to={`/project/${projectId}/reports`}>
            열기 <span aria-hidden="true">→</span>
          </Link>
        </div>
      </div>
    </section>
  );
}

function StartDialog({
  focus,
  onClose,
  onClosed,
}: {
  focus: 'create' | 'join' | null;
  onClose: () => void;
  onClosed: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [title, setTitle] = useState('');
  const [code, setCode] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // 모달을 닫았다 다시 열 때마다 이전 입력·오류·busy 잠금을 초기화합니다.
  useEffect(() => {
    setTitle('');
    setCode('');
    setError(null);
    setBusy(false);
  }, [focus]);

  const land = async (projectId: number) => {
    setBusy(false);
    await queryClient.invalidateQueries({ queryKey: ['projects'] });
    navigate(`/?project=${projectId}`);
    onClose();
  };

  const createProject = useCreateProject();
  const joinProject = useJoinProject();

  const create = async () => {
    const bad = titleProblem(title);
    if (bad !== null) {
      setError(bad);
      return;
    }
    setBusy(true);
    try {
      const made = await createProject.mutateAsync(title.trim());
      await land(made.project_id);
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : '만들지 못했습니다');
      setBusy(false);
    }
  };
  const join = async () => {
    const bad = codeProblem(code);
    if (bad !== null) {
      setError(bad);
      return;
    }
    setBusy(true);
    try {
      const joined = await joinProject.mutateAsync(normalizeCode(code));
      await land(joined.project_id);
    } catch (e) {
      setError(e instanceof ApiError ? e.detail : '참가하지 못했습니다');
      setBusy(false);
    }
  };

  return (
    <Dialog.Root
      open={focus !== null}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-backdrop" />
        <Dialog.Content
          className="dialog"
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            onClosed();
          }}
        >
          <Dialog.Title className="sec__title">프로젝트 시작하기</Dialog.Title>
          <Dialog.Description className="visually-hidden">
            새 프로젝트 이름을 입력해 만들거나, 팀 초대 코드로 기존 프로젝트에 참가합니다.
          </Dialog.Description>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (!busy) void create();
            }}
          >
            <label className="field">
              <span className="field__label">새 프로젝트 이름</span>
              <div className="sec__row">
                <input
                  className="input"
                  autoFocus={focus === 'create'}
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                />
                <button type="submit" className="btn btn--primary" disabled={busy}>
                  만들기
                </button>
              </div>
            </label>
          </form>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (!busy) void join();
            }}
          >
            <label className="field">
              <span className="field__label">또는 초대 코드로 참가</span>
              <div className="sec__row">
                <input
                  className="input input--num"
                  placeholder="ABCD-EFGH"
                  autoFocus={focus === 'join'}
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                />
                <button type="submit" className="btn btn--secondary" disabled={busy}>
                  참가
                </button>
              </div>
            </label>
          </form>
          <Problem>{error}</Problem>
          <Dialog.Close asChild>
            <button type="button" className="btn btn--ghost btn--sm">
              닫기
            </button>
          </Dialog.Close>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export default function Home() {
  const navigate = useNavigate();
  const { search } = useLocation();
  const projectsQuery = useProjects();
  const project = useMemo(
    () => homeProject(projectsQuery.data ?? [], requestedProjectId(search)),
    [projectsQuery.data, search],
  );
  const meetings = useMeetings(project?.project_id);
  const channels = useChannels(project?.project_id);
  const analytics = useAnalytics(project?.project_id);
  const preBrief = usePreMeetingBrief(project?.project_id);
  const m = useSettingsMutations(project?.project_id);
  const [starting, setStarting] = useState<'create' | 'join' | null>(null);
  const openerRef = useRef<HTMLButtonElement | null>(null);
  const start =
    (which: 'create' | 'join') => (event: MouseEvent<HTMLButtonElement>) => {
      openerRef.current = event.currentTarget;
      setStarting(which);
    };

  const [meetingFilter, setMeetingFilter] = useState<'all' | 'active' | 'done' | 'failed'>('all');
  const [showAllMeetings, setShowAllMeetings] = useState(false);
  const activeChannels = useMemo(() => (channels.data ?? []).slice(0, 6), [channels.data]);
  const sections = useMemo(() => sectionMeetings(meetings.data ?? []), [meetings.data]);
  const filteredRestMeetings = useMemo(() => {
    const base = sections.rest;
    if (meetingFilter === 'active') {
      return base.filter((x) => x.status === 'pending' || x.status === 'queued' || x.status === 'processing');
    }
    if (meetingFilter === 'done') return base.filter((x) => x.status === 'confirmed');
    if (meetingFilter === 'failed') return base.filter((x) => x.status === 'failed');
    return base;
  }, [sections.rest, meetingFilter]);
  const visibleRestMeetings =
    showAllMeetings || meetingFilter !== 'all'
      ? filteredRestMeetings
      : filteredRestMeetings.slice(0, 8);

  return (
    <AppShell
      projectId={project?.project_id}
      title={project?.title ?? '홈'}
      meta={
        project !== undefined ? (
          <span className="meta-chips">
            <span className="meta-chip">
              팀원 <strong>{project.member_count}</strong>
            </span>
            <span className="meta-chip">
              회의 <strong>{project.meeting_count}</strong>
            </span>
            {project.needs_review > 0 ? (
              <button
                type="button"
                className="meta-chip meta-chip--highlight"
                style={{ cursor: 'pointer', border: 'none' }}
                onClick={() => {
                  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                  document
                    .getElementById('home-needs-review')
                    ?.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
                }}
              >
                검토 필요 <strong>{project.needs_review}</strong>
              </button>
            ) : (
              <span className="meta-chip">
                검토 필요 <strong>0</strong>
              </span>
            )}
          </span>
        ) : undefined
      }
      actions={
        <div className="appbar__actions">
          <button type="button" className="btn btn--secondary btn--sm" onClick={start('create')}>
            + 새 프로젝트
          </button>
          <button type="button" className="btn btn--secondary btn--sm" onClick={start('join')}>
            초대 코드로 참가
          </button>
        </div>
      }
    >
      <div className="panes tf-home-panes">
        <section className="pane" style={project !== undefined ? { flex: '1 1 68%' } : undefined}>
          <div className="pane__body">
            {/* 팀 라운지: 단일 주 CTA + 대면 녹음 보조 버튼 + 채널 바로가기 */}
            {project !== undefined && (
              <div className="tf-mobile-hero tf-lounge-hero" role="region" aria-label="회의 바로 시작">
                <div className="tf-mobile-hero__head">
                  <div className="tf-lounge-hero__lead">
                    <span className="tf-lounge-live-dot" aria-hidden="true" />
                    <div>
                      <span className="tf-mobile-hero__eyebrow">팀 라운지</span>
                      <h2 className="tf-mobile-hero__title">음성 · 화상 회의실</h2>
                    </div>
                  </div>
                  <div className="tf-row-actions">
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      onClick={() => triggerInstantCall(project.project_id, 'single')}
                      title="기기 1대로 대면 회의를 녹음하고 발언자를 자동으로 구분합니다"
                    >
                      대면 녹음
                    </button>
                    <button
                      type="button"
                      className="btn btn--primary btn--sm"
                      onClick={() => triggerInstantCall(project.project_id)}
                    >
                      회의실 열기
                    </button>
                  </div>
                </div>
                <div className="tf-lounge-channels" aria-label="팀 채널 바로가기">
                  <span className="tf-lounge-channels__label">채널</span>
                  {activeChannels.length > 0 ? (
                    activeChannels.map((ch) => (
                      <Link
                        key={ch.id}
                        className={`tf-lounge-ch-pill${ch.kind === 'voice' ? ' tf-lounge-ch-pill--voice' : ''}`}
                        to={`${appSecondaryHref('chat', project.project_id)}?channel=${ch.id}`}
                      >
                        {ch.kind === 'voice' ? (
                          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" aria-hidden="true">
                            <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
                            <path d="M15.54 8.46a5 5 0 0 1 0 7.07" />
                          </svg>
                        ) : (
                          <span aria-hidden="true">#</span>
                        )}
                        <span>{ch.name}</span>
                      </Link>
                    ))
                  ) : (
                    <Link
                      className="tf-lounge-ch-pill"
                      to={appSecondaryHref('chat', project.project_id)}
                    >
                      <span># 채널 시작하기 →</span>
                    </Link>
                  )}
                </div>
              </div>
            )}

            {project !== undefined && (
              <PreMeetingBriefCard projectId={project.project_id} brief={preBrief.data} />
            )}

            {projectsQuery.isPending && (
              <div className="empty" role="status">
                프로젝트를 불러오는 중…
              </div>
            )}
            {projectsQuery.isError && (
              <Problem>
                <span>
                  {describeLoadFailure(
                    '프로젝트 목록',
                    projectsQuery.error instanceof ApiError ? projectsQuery.error.status : null,
                  )}
                </span>{' '}
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => void projectsQuery.refetch()}
                >
                  다시 시도
                </button>
              </Problem>
            )}
            {projectsQuery.isSuccess && project === undefined && (
              <div className="empty">
                <p style={{ margin: 0 }}>{emptyProjectsMessage()}</p>
                <div className="sec__row" style={{ justifyContent: 'center', marginTop: 'var(--sp-5)' }}>
                  <button
                    type="button"
                    className="btn btn--primary"
                    onClick={start('create')}
                  >
                    새 프로젝트 만들기
                  </button>
                  <button
                    type="button"
                    className="btn btn--secondary"
                    onClick={start('join')}
                  >
                    초대 코드로 참가
                  </button>
                </div>
              </div>
            )}
            {project !== undefined && meetings.isSuccess && (meetings.data?.length ?? 0) === 0 && (
              <div className="card tf-quickstart-card">
                <div className="tf-quickstart-card__lead">
                  <strong>첫 회의를 시작해 보세요</strong>
                  <span className="t12 muted">녹음 · AI 업무 정리 → 칸반 · 기여도 자동 연결</span>
                </div>
                <div className="tf-quickstart-card__actions">
                  <button
                    type="button"
                    className="btn btn--primary btn--sm"
                    disabled={m.openMeeting.isPending}
                    onClick={() =>
                      m.openMeeting.mutate(undefined, {
                        onSuccess: (meeting) => navigate(`/meeting/${meeting.meeting_id}/lobby`),
                      })
                    }
                  >
                    첫 회의 시작하기
                  </button>
                  <Link to={`/project/${project.project_id}/chat`} className="btn btn--secondary btn--sm">
                    채팅
                  </Link>
                  {project.member_count <= 1 && (
                    <Link to={`/project/${project.project_id}/settings/general`} className="btn btn--secondary btn--sm">
                      팀원 초대
                    </Link>
                  )}
                </div>
              </div>
            )}

            {meetings.isError && (
              <Problem>
                <span>
                  {describeLoadFailure(
                    '회의 목록',
                    meetings.error instanceof ApiError ? meetings.error.status : null,
                  )}
                </span>{' '}
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => void meetings.refetch()}
                >
                  다시 시도
                </button>
              </Problem>
            )}

            {(projectsQuery.data?.length ?? 0) >= 2 && (
              <div style={{ marginBottom: 'var(--sp-5)' }}>
                <details className="disc tf-proj-disc">
                  <summary>
                    전체 프로젝트 전환 ({projectsQuery.data!.length}개 · 가나다순)
                  </summary>
                  <div className="sec__list" style={{ marginTop: 'var(--sp-3)' }}>
                    {[...projectsQuery.data!]
                      .sort((a, b) => a.title.localeCompare(b.title, 'ko'))
                      .map((p) => (
                        <div key={p.project_id} className="mrow">
                          <span className="mrow__title">
                            <Link to={`/?project=${p.project_id}`}>{p.title}</Link>
                          </span>
                          <span className="mrow__when">
                            팀원 {p.member_count} · 회의 {p.meeting_count}
                          </span>
                          <span className="mrow__state">
                            {p.needs_review > 0 ? `검토 필요 ${p.needs_review}건` : '검토 대기 없음'}
                          </span>
                          <span className="mrow__action">
                            <Link className="btn btn--secondary btn--sm" to={`/?project=${p.project_id}`}>
                              열기
                            </Link>
                          </span>
                        </div>
                      ))}
                  </div>
                </details>
              </div>
            )}

            {sections.needsReview.length > 0 && (
              <section id="home-needs-review" className="mgroup">
                <h2 className="mgroup__title">
                  <StatusChip status="needs_review" />
                  <span className="mgroup__count num">{sections.needsReview.length}</span>
                </h2>
                {sections.needsReview.map((meeting) => (
                  <MeetingRow
                    key={meeting.meeting_id}
                    meeting={meeting as MeetingSummary}
                    projectId={project?.project_id ?? 0}
                    waiting
                  />
                ))}
              </section>
            )}

            {sections.rest.length > 0 && (
              <section className="mgroup mgroup--flat">
                <div className="tf-section-subhdr" style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '8px' }}>
                  <span>최근 회의 목록 ({sections.rest.length})</span>
                  {sections.rest.length >= 2 && (
                    <div className="kboard-filters" style={{ padding: 0, borderBottom: 0, background: 'transparent' }} role="group" aria-label="회의 상태 필터">
                      {[
                        { id: 'all' as const, label: '전체' },
                        { id: 'active' as const, label: '대기·처리 중' },
                        { id: 'done' as const, label: '검토 완료' },
                        { id: 'failed' as const, label: '처리 실패' },
                      ].map((tab) => (
                        <button
                          key={tab.id}
                          type="button"
                          className={`kboard-filter-chip${meetingFilter === tab.id ? ' is-active' : ''}`}
                          aria-pressed={meetingFilter === tab.id}
                          onClick={() => setMeetingFilter(tab.id)}
                        >
                          {tab.label}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                {visibleRestMeetings.length === 0 ? (
                  <p className="t12 muted" style={{ padding: '12px 0' }}>
                    선택한 상태에 해당하는 회의가 없습니다.
                  </p>
                ) : (
                  visibleRestMeetings.map((meeting) => (
                    <MeetingRow
                      key={meeting.meeting_id}
                      meeting={meeting as MeetingSummary}
                      projectId={project?.project_id ?? 0}
                      waiting={false}
                    />
                  ))
                )}
                {meetingFilter === 'all' && filteredRestMeetings.length > 8 && (
                  <div style={{ marginTop: 'var(--sp-3)', textAlign: 'center' }}>
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => setShowAllMeetings((prev) => !prev)}
                    >
                      {showAllMeetings
                        ? '최근 8건만 접기'
                        : `나머지 ${filteredRestMeetings.length - 8}건 더 보기`}
                    </button>
                  </div>
                )}
              </section>
            )}

            {m.openMeeting.isError && (
              <Problem>
                {describeActionFailure(
                  '회의 열기',
                  m.openMeeting.error instanceof ApiError ? m.openMeeting.error.status : null,
                  m.openMeeting.error instanceof ApiError ? m.openMeeting.error.detail : null,
                )}
              </Problem>
            )}
          </div>
        </section>
        {project !== undefined && (
          <ProjectHealthPane
            projectId={project.project_id}
            analytics={analytics.data}
            isError={analytics.isError}
            errorStatus={analytics.error instanceof ApiError ? analytics.error.status : null}
            onRetry={() => void analytics.refetch()}
          />
        )}
      </div>
      <StartDialog
        focus={starting}
        onClose={() => setStarting(null)}
        onClosed={() => openerRef.current?.focus()}
      />
    </AppShell>
  );
}
