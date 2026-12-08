import { useEffect, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { Problem } from '../components/Problem.tsx';
import { detailOf, statusOf } from '../api/client.ts';
import {
  useMarkNotificationsRead,
  useNotifications,
  useUnreadNotifications,
} from '../api/hooks.ts';
import { appRailHref } from '@lib/nav/rail.ts';
import {
  canMarkAllRead,
  describeKind,
  emptyNote,
  hrefFor,
  isUrgent,
  timeLabel,
  type Notice,
} from '@lib/notifications/view.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';

const NOTIFICATION_CAP = 50;

export default function Notifications() {
  const params = useParams();
  const rawProjectId = Number(params['projectId']);
  const validProjectId =
    Number.isInteger(rawProjectId) && rawProjectId > 0 ? rawProjectId : undefined;
  const list = useNotifications(validProjectId);
  const unreadQuery = useUnreadNotifications(validProjectId);
  const markRead = useMarkNotificationsRead(validProjectId);
  const [filter, setFilter] = useState<'all' | 'unread' | 'deadline'>('all');

  const rawUnreadCount = unreadQuery.data?.unread_count;
  const prevUnreadRef = useRef<number | undefined>(undefined);
  const refetchList = list.refetch;
  useEffect(() => {
    if (
      rawUnreadCount !== undefined &&
      prevUnreadRef.current !== undefined &&
      rawUnreadCount !== prevUnreadRef.current
    ) {
      void refetchList();
    }
    prevUnreadRef.current = rawUnreadCount;
  }, [rawUnreadCount, refetchList]);

  useEffect(() => {
    setFilter('all');
    prevUnreadRef.current = undefined;
  }, [validProjectId]);

  const cannotLoad =
    validProjectId === undefined
      ? describeLoadFailure('프로젝트', 404)
      : list.error == null
        ? null
        : describeLoadFailure('알림', statusOf(list.error));

  const all = (list.data ?? []).filter((n) => n.kind !== 'github');
  const isStoredUnread = (n: Notice) => n.notification_id !== null && !n.read;
  const storedUnreadCount = all.filter(isStoredUnread).length;
  const unreadCount = unreadQuery.isSuccess ? (rawUnreadCount ?? 0) : storedUnreadCount;
  const canReadAll = canMarkAllRead(unreadCount);
  const deadlineCount = all.filter((n) => n.notification_id === null).length;
  const items =
    filter === 'unread'
      ? all.filter(isStoredUnread)
      : filter === 'deadline'
        ? all.filter((n) => n.notification_id === null)
        : all;
  const empty = emptyNote();

  const spaTarget = (notice: Notice): { internal: string } | { external: string } | null => {
    if (validProjectId === undefined) return null;
    if (notice.meeting_id !== null) {
      return { internal: `/meeting/${notice.meeting_id}/lobby` };
    }
    if (notice.task_id !== null) {
      return { internal: `${appRailHref('kanban', validProjectId)}?task=${notice.task_id}` };
    }
    if (notice.message_id !== null) {
      return {
        internal:
          notice.channel_id !== null
            ? `/project/${validProjectId}/chat?channel=${notice.channel_id}`
            : `/project/${validProjectId}/chat`,
      };
    }
    const legacy = hrefFor(notice, validProjectId);
    if (legacy === null) return null;
    if (legacy.startsWith('/app/')) return { internal: legacy.slice('/app'.length) };
    return { internal: `/?project=${validProjectId}` };
  };

  return (
    <AppShell
      title="알림"
      projectId={validProjectId}
      meta={
        <span className="meta-chips">
          <span className="meta-chip">
            미확인 <strong className="num">{cannotLoad === null && (unreadQuery.isSuccess || list.isSuccess) ? unreadCount : '—'}</strong>
          </span>
          <span className="meta-chip">
            전체 <strong className="num">{cannotLoad === null && list.isSuccess ? all.length : '—'}</strong>
          </span>
        </span>
      }
      actions={
        cannotLoad === null && list.isSuccess ? (
          <div className="appbar__actions">
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              disabled={list.isFetching}
              onClick={() => {
                void list.refetch();
                void unreadQuery.refetch();
              }}
            >
              {list.isFetching ? '새로고침 중…' : '새로고침'}
            </button>
            <button
              type="button"
              className={`btn btn--secondary btn--sm${!canReadAll ? ' btn--unmet' : ''}`}
              aria-disabled={!canReadAll || markRead.isPending}
              aria-describedby={!canReadAll ? 'mark-all-why' : undefined}
              onClick={() => {
                if (!canReadAll || markRead.isPending) return;
                markRead.mutate({ notification_ids: [], all_unread: true });
              }}
            >
              {markRead.isPending ? '처리 중…' : '모두 읽음으로'}
            </button>
          </div>
        ) : undefined
      }
    >
      <div className="panes">
        <section className="pane">
          <div className="pane__head">
            <h2 className="pane__title">알림 함</h2>
            {cannotLoad === null && list.isSuccess && (
              <div className="kboard-filters" style={{ padding: 0, borderBottom: 0, background: 'transparent', marginLeft: 'auto' }} role="group" aria-label="알림 필터">
                {[
                  { id: 'all' as const, label: `전체 (${all.length})` },
                  { id: 'unread' as const, label: `안 읽음 (${storedUnreadCount})` },
                  { id: 'deadline' as const, label: `마감 알림 (${deadlineCount})` },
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
              </div>
            )}
          </div>
          <div className="pane__body">
            {cannotLoad === null && list.isSuccess && !canReadAll && (
              <p className="t12 faint" id="mark-all-why" style={{ marginBottom: 'var(--sp-3)' }}>
                읽지 않은 알림이 없습니다. 마감 알림은 업무를 완료하면 사라집니다.
              </p>
            )}
            {cannotLoad === null && list.isSuccess && (list.data?.length ?? 0) >= NOTIFICATION_CAP && (
              <p className="t12 muted" style={{ marginBottom: 'var(--sp-3)' }}>
                최근 알림 최대 {NOTIFICATION_CAP}건까지 표시합니다. 「모두 읽음으로」는 목록 밖 미확인 알림까지 함께 처리합니다.
              </p>
            )}
            {markRead.isError && (
              <Problem>
                {describeActionFailure(
                  '알림 읽음 표시',
                  statusOf(markRead.error),
                  detailOf(markRead.error),
                )}
              </Problem>
            )}
            {cannotLoad !== null ? (
              <Problem>
                <span>{cannotLoad}</span>{' '}
                <button type="button" className="btn btn--ghost btn--sm" onClick={() => void list.refetch()}>
                  다시 시도
                </button>
              </Problem>
            ) : list.isPending ? (
              <p className="t13 muted">알림을 불러오는 중입니다…</p>
            ) : items.length === 0 ? (
              <div className="empty">
                <p style={{ margin: '0 0 6px', fontWeight: 600 }}>
                  {filter === 'unread'
                    ? '읽지 않은 알림이 없습니다'
                    : filter === 'deadline'
                      ? '임박했거나 지난 마감 알림이 없습니다'
                      : empty.what}
                </p>
                {filter !== 'all' && all.length > 0 ? (
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    onClick={() => setFilter('all')}
                  >
                    전체 알림 보기 ({all.length}건)
                  </button>
                ) : (
                  <>
                    <p className="t12 muted" style={{ margin: '0 0 4px' }}>{empty.why}</p>
                    <p className="t12 faint" style={{ margin: 0 }}>{empty.how}</p>
                  </>
                )}
              </div>
            ) : (
              <div className="tf-notice-list">
                {items.map((n, index) => {
                  const when = timeLabel(n);
                  const dest = spaTarget(n);
                  const urgent = isUrgent(n);
                  return (
                    <article
                      key={`${n.kind}-${n.notification_id ?? index}-${n.at}`}
                      className={`tf-notice-item${!n.read ? ' is-unread' : ''}${urgent ? ' is-urgent' : ''}`}
                    >
                      <div className="tf-notice-item__top">
                        <span className={`tf-notice-kind${urgent ? ' is-urgent' : ''}`}>
                          {describeKind(n.kind)}
                        </span>
                        {!n.read && n.notification_id !== null && (
                          <span className="tf-notice-dot" aria-label="읽지 않음" />
                        )}
                        {when !== null && <span className="t12 faint num">{when}</span>}
                      </div>
                      <p className="tf-notice-item__text">{n.text}</p>
                      <div className="tf-notice-item__actions">
                        {dest !== null && 'internal' in dest && (
                          <Link
                            to={dest.internal}
                            className="btn btn--secondary btn--sm"
                            onClick={() => {
                              if (n.notification_id !== null && !n.read) {
                                markRead.mutate({ notification_ids: [n.notification_id], all_unread: false });
                              }
                            }}
                          >
                            바로 보기 →
                          </Link>
                        )}
                        {dest !== null && 'external' in dest && (
                          <a
                            href={dest.external}
                            className="btn btn--secondary btn--sm"
                            onClick={() => {
                              if (n.notification_id !== null && !n.read) {
                                markRead.mutate({ notification_ids: [n.notification_id], all_unread: false });
                              }
                            }}
                          >
                            열기 →
                          </a>
                        )}
                        {n.notification_id !== null && !n.read && (
                          <button
                            type="button"
                            className="btn btn--ghost btn--sm"
                            disabled={markRead.isPending}
                            onClick={() =>
                              markRead.mutate({ notification_ids: [n.notification_id!], all_unread: false })
                            }
                          >
                            읽음 표시
                          </button>
                        )}
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
