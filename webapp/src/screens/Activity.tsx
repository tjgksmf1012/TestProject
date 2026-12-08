import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { Problem } from '../components/Problem.tsx';
import { api, statusOf } from '../api/client.ts';
import { useActivity, type ActivityEntry } from '../api/hooks.ts';
import { describeEmptyActivity } from '@lib/activity/empty.ts';
import { describeTime } from '@lib/chat/view.ts';
import { teamDateOf } from '@lib/time/calendar.ts';
import { describeLoadFailure } from '@lib/ui/load.ts';

const PAGE_LIMIT = 100;
const REMOVES_TARGET = new Set([
  'task_deleted',
  'member_removed',
  'meeting_discarded',
  'meeting_cancelled',
  'data_revoked',
]);

function targetHref(entry: ActivityEntry, projectId: number | undefined): string | null {
  if (projectId === undefined || REMOVES_TARGET.has(entry.action)) return null;
  const t = entry.target || '';
  const taskMatch = /^task:(\d+)$/.exec(t) ?? /^tasks\/(\d+)$/.exec(t);
  if (taskMatch) return `/project/${projectId}/kanban?task=${taskMatch[1]}`;
  const meetingMatch = /^meetings?[:/](\d+)$/.exec(t);
  if (meetingMatch) return `/meeting/${meetingMatch[1]}/lobby`;
  if (t.startsWith('final_contributions')) return `/project/${projectId}/contributions`;
  if (t.startsWith('members/')) return `/project/${projectId}/settings/members`;
  if (t.startsWith('projects/')) return `/project/${projectId}/settings/general`;
  return null;
}

function csvCell(value: string): string {
  const safe = /^[=+\-@\t\r]/.test(value) ? `'${value}` : value;
  return `"${safe.replace(/"/g, '""')}"`;
}

export default function Activity() {
  const params = useParams();
  const rawProjectId = Number(params['projectId']);
  const validProjectId =
    Number.isInteger(rawProjectId) && rawProjectId > 0 ? rawProjectId : undefined;
  const activity = useActivity(validProjectId, PAGE_LIMIT);
  const [filter, setFilter] = useState<'all' | 'contribution' | 'general'>('all');
  const [keyword, setKeyword] = useState('');
  const [olderEntries, setOlderEntries] = useState<ActivityEntry[]>([]);
  const [lastOlderPageSize, setLastOlderPageSize] = useState<number>(0);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderExhausted, setOlderExhausted] = useState(false);
  const [olderError, setOlderError] = useState<string | null>(null);
  const olderAbortRef = useRef<AbortController | null>(null);
  const activeProjectRef = useRef<number | undefined>(validProjectId);
  activeProjectRef.current = validProjectId;

  useEffect(() => {
    olderAbortRef.current?.abort();
    olderAbortRef.current = null;
    setFilter('all');
    setKeyword('');
    setOlderEntries([]);
    setLastOlderPageSize(0);
    setLoadingOlder(false);
    setOlderExhausted(false);
    setOlderError(null);
  }, [validProjectId]);

  useEffect(() => () => olderAbortRef.current?.abort(), []);

  const cannotLoad =
    validProjectId === undefined
      ? describeLoadFailure('프로젝트', 404)
      : activity.error == null
        ? null
        : describeLoadFailure('활동 기록', statusOf(activity.error));

  const entries = useMemo(() => {
    const base = activity.data ?? [];
    if (olderEntries.length === 0) return base;
    const seen = new Set(base.map((e) => e.id));
    return [...base, ...olderEntries.filter((e) => !seen.has(e.id))];
  }, [activity.data, olderEntries]);

  const mayHaveMore =
    !olderExhausted &&
    ((olderEntries.length === 0 && (activity.data?.length ?? 0) >= PAGE_LIMIT) ||
      (olderEntries.length > 0 && lastOlderPageSize >= PAGE_LIMIT));

  const loadOlder = async () => {
    if (validProjectId === undefined || loadingOlder || entries.length === 0) return;
    const reqProjectId = validProjectId;
    const lastId = entries[entries.length - 1]!.id;
    olderAbortRef.current?.abort();
    const ctrl = new AbortController();
    olderAbortRef.current = ctrl;
    setLoadingOlder(true);
    setOlderError(null);
    try {
      const page = await api.get<ActivityEntry[]>(
        `/api/projects/${reqProjectId}/activity?limit=${PAGE_LIMIT}&before_id=${lastId}`,
        ctrl.signal,
      );
      if (ctrl.signal.aborted || activeProjectRef.current !== reqProjectId) return;
      setLastOlderPageSize(page.length);
      if (page.length < PAGE_LIMIT) setOlderExhausted(true);
      if (page.length > 0) {
        setOlderEntries((prev) => {
          const seen = new Set(prev.map((e) => e.id));
          return [...prev, ...page.filter((e) => !seen.has(e.id))];
        });
      }
    } catch (err) {
      if (ctrl.signal.aborted || activeProjectRef.current !== reqProjectId) return;
      setOlderError(describeLoadFailure('이전 활동 기록', statusOf(err)));
    } finally {
      if (activeProjectRef.current === reqProjectId) {
        setLoadingOlder(false);
      }
    }
  };

  const touchCount = entries.filter((e) => e.touches_contribution).length;
  const generalCount = entries.length - touchCount;
  const shown = useMemo(() => {
    const needle = keyword.trim().toLowerCase();
    return entries.filter((e) => {
      if (filter === 'contribution' && !e.touches_contribution) return false;
      if (filter === 'general' && e.touches_contribution) return false;
      if (needle !== '') {
        const hay = `${e.label} ${e.target_label} ${e.who ?? '시스템'}`.toLowerCase();
        if (!hay.includes(needle)) return false;
      }
      return true;
    });
  }, [entries, filter, keyword]);

  const exportCsv = () => {
    const lines = [
      ['시각', '구분', '작업자', '행동', '대상'].map(csvCell).join(','),
      ...shown.map((e) =>
        [
          `${teamDateOf(e.at) ?? ''} ${describeTime(e.at)}`.trim(),
          e.touches_contribution ? '기여도 반영' : '일반 결정',
          e.who ?? '시스템',
          e.label,
          e.target_label || e.target,
        ]
          .map(csvCell)
          .join(','),
      ),
    ];
    const blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `project-${validProjectId ?? 'team'}-activity.csv`;
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const empty = describeEmptyActivity();
  const hasFilter = filter !== 'all' || keyword.trim() !== '';

  return (
    <AppShell
      title="활동 기록"
      projectId={validProjectId}
      meta={
        <span className="meta-chips">
          <span className="meta-chip">
            표시 <strong className="num">{cannotLoad === null && activity.isSuccess ? entries.length : '—'}</strong>건
            {mayHaveMore ? '+' : ''}
          </span>
          <span className="meta-chip">
            기여도 반영 <strong className="num">{cannotLoad === null && activity.isSuccess ? touchCount : '—'}</strong>건
          </span>
        </span>
      }
      actions={
        cannotLoad === null && activity.isSuccess && shown.length > 0 ? (
          <div className="appbar__actions">
            <button type="button" className="btn btn--secondary btn--sm" onClick={exportCsv}>
              CSV 내보내기
            </button>
          </div>
        ) : undefined
      }
    >
      <div className="panes">
        <section className="pane">
          <div className="pane__head">
            <h2 className="pane__title">팀 활동 기록</h2>
            <span className="t12 muted">읽기 전용 기록</span>
            {cannotLoad === null && activity.isSuccess && (
              <div
                className="kboard-filters"
                style={{ padding: 0, borderBottom: 0, background: 'transparent', marginLeft: 'auto' }}
                role="group"
                aria-label="활동 필터"
              >
                {[
                  { id: 'all' as const, label: `전체 (${entries.length})` },
                  { id: 'contribution' as const, label: `기여도 반영 (${touchCount})` },
                  { id: 'general' as const, label: `일반 결정 (${generalCount})` },
                ].map((chip) => (
                  <button
                    key={chip.id}
                    type="button"
                    className={`kboard-filter-chip${filter === chip.id ? ' is-active' : ''}`}
                    aria-pressed={filter === chip.id}
                    onClick={() => setFilter(chip.id)}
                  >
                    {chip.label}
                  </button>
                ))}
                <input
                  type="search"
                  className="input input--sm"
                  style={{ width: '160px' }}
                  aria-label="활동 기록 검색"
                  placeholder="작업자·내용 검색"
                  value={keyword}
                  onChange={(e) => setKeyword(e.target.value)}
                />
              </div>
            )}
          </div>
          <div className="pane__body">
            {cannotLoad !== null ? (
              <Problem>
                <span>{cannotLoad}</span>{' '}
                <button type="button" className="btn btn--ghost btn--sm" onClick={() => void activity.refetch()}>
                  다시 시도
                </button>
              </Problem>
            ) : activity.isPending ? (
              <p className="t13 muted">활동 기록을 불러오는 중입니다…</p>
            ) : shown.length === 0 ? (
              <div className="empty">
                <p style={{ margin: '0 0 6px', fontWeight: 600 }}>
                  {entries.length === 0 ? '아직 기록된 활동이 없습니다' : '선택한 조건에 해당하는 기록이 없습니다'}
                </p>
                {hasFilter && entries.length > 0 ? (
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    onClick={() => {
                      setFilter('all');
                      setKeyword('');
                    }}
                  >
                    필터 초기화
                  </button>
                ) : (
                  <>
                    <p className="t12 muted" style={{ margin: '0 0 4px' }}>{empty.why}</p>
                    <p className="t12 faint" style={{ margin: 0 }}>{empty.how}</p>
                  </>
                )}
              </div>
            ) : (
              <>
                <ul className="tf-act-list">
                  {shown.map((entry) => {
                    const href = targetHref(entry, validProjectId);
                    return (
                      <li
                        key={entry.id}
                        className={`tf-act-item${entry.touches_contribution ? ' is-weighty' : ''}`}
                      >
                        <div className="tf-act-item__top">
                          <time className="num t12 muted" dateTime={entry.at}>
                            {teamDateOf(entry.at) ?? ''} {describeTime(entry.at)}
                          </time>
                          {entry.touches_contribution && (
                            <span className="tf-act-tag">기여도 반영</span>
                          )}
                          <span className="tf-act-who t12">{entry.who ?? '시스템'}</span>
                        </div>
                        <div className="tf-act-item__body">
                          <strong>{entry.label}</strong>
                          {entry.target_label !== '' && (
                            href !== null ? (
                              <span className="muted">
                                {' · '}
                                <Link to={href}>{entry.target_label}</Link>
                              </span>
                            ) : (
                              <span className="muted"> · {entry.target_label}</span>
                            )
                          )}
                        </div>
                      </li>
                    );
                  })}
                </ul>
                {olderError !== null && <Problem>{olderError}</Problem>}
                {mayHaveMore && (
                  <div style={{ marginTop: 'var(--sp-4)', textAlign: 'center' }}>
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      disabled={loadingOlder}
                      onClick={() => void loadOlder()}
                    >
                      {loadingOlder ? '불러오는 중…' : '이전 기록 더 보기'}
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
