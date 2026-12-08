import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { Problem } from '../components/Problem.tsx';
import { detailOf, statusOf } from '../api/client.ts';
import {
  useGenerateMeetingMinutes,
  useGenerateReport,
  useMeetings,
  useReportDetail,
  useReports,
} from '../api/hooks.ts';
import {
  describeConfidence,
  describeFinal,
  describeRange,
  describeReportType,
  describeWhen,
  emptyReports,
  gapsOf,
  personGapsHeading,
  subjectOf,
  teamReasonsHeading,
  tooNewToRender,
  toPlainText,
  type Block,
  type Person,
  type ReportContent,
} from '@lib/reports/view.ts';
import { teamDateTime } from '@lib/time/calendar.ts';
import { copySucceeded, copyText, describeCopy } from '@lib/ui/copy.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';
import { meetingLabel } from '@lib/ui/naming.ts';

function PersonBlockRow({ person, hideTeamReasons = false }: { person: Person; hideTeamReasons?: boolean }) {
  const confidence = describeConfidence(person);
  const holes = gapsOf(person);
  const final = describeFinal(person);
  return (
    <div className="tf-rep-person">
      <div className="tf-rep-person__who">
        <strong>{person.name}</strong>
        <span className="t12 muted">{person.role}</span>
      </div>
      <div className="tf-rep-person__val">
        <p className={`num ${person.measured ? 'tf-rep-range' : 'gap'}`}>{describeRange(person)}</p>
        {confidence !== null && <p className="t12 muted">{confidence}</p>}
        {person.measured && <p className="t12 muted num">근거 {person.evidence_count}건</p>}
      </div>
      <div className="tf-rep-person__why">
        {!hideTeamReasons && person.reasons.length > 0 && (
          <>
            <p className="t12 faint" style={{ margin: '0 0 2px', fontWeight: 600 }}>{teamReasonsHeading()}</p>
            <ul className="tf-rep-notes">
              {person.reasons.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
          </>
        )}
        {holes.length > 0 && (
          <>
            <p className="t12 gap" style={{ margin: '6px 0 2px', fontWeight: 600 }}>{personGapsHeading()}</p>
            <ul className="tf-rep-notes tf-rep-notes--gap">
              {holes.map((h) => (
                <li key={h}>{h}</li>
              ))}
            </ul>
          </>
        )}
        {final !== null && <p className="t12" style={{ margin: '6px 0 0', color: 'var(--c-evidence)', fontWeight: 600 }}>{final}</p>}
      </div>
    </div>
  );
}

function ReportBlock({ block }: { block: Block }) {
  switch (block.kind) {
    case 'heading':
      return <h3 className="tf-rep-h2">{block.text}</h3>;
    case 'paragraph':
      return <p className="t13" style={{ lineHeight: 1.6 }}>{block.text}</p>;
    case 'facts':
      return (
        <dl className="tf-rep-facts">
          {block.items.map((item) => (
            <div className="tf-rep-fact" key={item.label}>
              <dt>{item.label}</dt>
              <dd className={item.gap ? 'gap' : 'num'}>
                {item.gap ? '못 쟀습니다' : item.value}
                {item.note !== undefined && item.note !== '' && (
                  <span className="t12 muted" style={{ display: 'block', marginTop: '2px' }}>{item.note}</span>
                )}
              </dd>
            </div>
          ))}
        </dl>
      );
    case 'list':
      return block.items.length === 0 ? (
        <p className="t13 muted">{block.empty_note}</p>
      ) : (
        <ul className="tf-rep-list">
          {block.items.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      );
    case 'people': {
      // ⚠️ 서버가 이름 순으로 내려준 순서를 그대로 사용합니다 (재정렬 금지).
      // 모든 팀원이 동일한 팀 공통 참고 사유를 갖고 있다면 카드마다 반복하지 않고 상단에 1회만 묶어 표시합니다.
      const firstReasons = block.people[0]?.reasons ?? [];
      const shareSameReasons =
        block.people.length >= 2 &&
        firstReasons.length > 0 &&
        block.people.every(
          (p) =>
            p.reasons.length === firstReasons.length &&
            p.reasons.every((r, i) => r === firstReasons[i]),
        );
      return (
        <div className="tf-rep-people">
          {shareSameReasons && (
            <div className="tf-rep-shared-reasons">
              <p className="t12 faint" style={{ margin: '0 0 4px', fontWeight: 600 }}>
                {teamReasonsHeading()}
              </p>
              <ul className="tf-rep-notes">
                {firstReasons.map((r) => (
                  <li key={r}>{r}</li>
                ))}
              </ul>
            </div>
          )}
          {block.people.map((person, index) => (
            <PersonBlockRow
              key={`${index}/${person.name}/${person.role}`}
              person={person}
              hideTeamReasons={shareSameReasons}
            />
          ))}
        </div>
      );
    }
    case 'gap':
      return <p className="t13 gap">{block.text}</p>;
  }
}

function ReportContentBody({ content, generatedAt }: { content: ReportContent; generatedAt?: string }) {
  if (tooNewToRender(content)) {
    return (
      <p className="t13 gap">
        이 보고서는 더 새로운 형식으로 만들어졌습니다. 앱을 업데이트해 주세요 — 내용이 빈 것이 아닙니다.
      </p>
    );
  }
  const genText = generatedAt ? teamDateTime(generatedAt) : null;
  return (
    <div className="tf-rep-doc">
      <h2 className="tf-rep-title">{content.title}</h2>
      {genText !== null && (
        <p className="t12 muted num" style={{ margin: '0 0 var(--sp-3)' }}>
          생성 시각: {genText} (팀 달력 기준)
        </p>
      )}
      {content.notices.length > 0 && (
        <div className="tf-rep-notices" role="note">
          {content.notices.map((notice) => (
            <p key={notice} style={{ margin: '0 0 4px' }}>{notice}</p>
          ))}
        </div>
      )}
      {content.blocks.map((block, idx) => (
        <ReportBlock key={idx} block={block} />
      ))}
    </div>
  );
}

type TypeFilter = 'all' | 'meeting_minutes' | 'weekly' | 'final';

export default function Reports() {
  const params = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const rawProjectId = Number(params['projectId']);
  const pid = Number.isInteger(rawProjectId) && rawProjectId > 0 ? rawProjectId : undefined;

  const reports = useReports(pid);
  const meetings = useMeetings(pid);
  const generate = useGenerateReport(pid);
  const generateMinutes = useGenerateMeetingMinutes(pid);

  const [typeFilter, setTypeFilter] = useState<TypeFilter>('all');
  const [showAllUnminuted, setShowAllUnminuted] = useState(false);
  const [makingMinutesFor, setMakingMinutesFor] = useState<number | null>(null);
  const [minutesError, setMinutesError] = useState<string | null>(null);
  const detailPaneRef = useRef<HTMLElement | null>(null);

  const allRows = useMemo(() => reports.data ?? [], [reports.data]);
  const rows = useMemo(
    () => (typeFilter === 'all' ? allRows : allRows.filter((r) => r.report_type === typeFilter)),
    [allRows, typeFilter],
  );
  // FE-013: 현재 필터 목록(rows)에 속하는 보고서만 선택해 필터와 상세창 불일치를 방지한다.
  const requestedId = Number(searchParams.get('report'));
  const selectedId =
    Number.isFinite(requestedId) && rows.some((r) => r.id === requestedId)
      ? requestedId
      : rows[0]?.id ?? null;

  const detail = useReportDetail(selectedId);
  const [copyNote, setCopyNote] = useState<string | null>(null);
  const [copyError, setCopyError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  useEffect(() => {
    setCopyNote(null);
    setCopyError(null);
  }, [selectedId]);

  useEffect(() => {
    setTypeFilter('all');
    setActionMsg(null);
    setMinutesError(null);
  }, [pid]);

  const listError =
    pid === undefined
      ? describeLoadFailure('프로젝트', 404)
      : reports.error == null
        ? null
        : describeLoadFailure('보고서 목록', statusOf(reports.error));
  const detailError =
    detail.error == null ? null : describeLoadFailure('보고서 본문', statusOf(detail.error));

  const meetingCount = meetings.isSuccess ? meetings.data.length : null;
  const empty = emptyReports(meetingCount);

  const meetingsWithoutMinutes = useMemo(() => {
    const existingMeetingIds = new Set(
      allRows.filter((r) => r.report_type === 'meeting_minutes' && r.meeting_id !== null).map((r) => r.meeting_id),
    );
    return (meetings.data ?? []).filter(
      (mt) =>
        (mt.status === 'needs_review' || mt.status === 'confirmed') &&
        !existingMeetingIds.has(mt.meeting_id),
    );
  }, [meetings.data, allRows]);

  const selectReport = (id: number, scrollOnMobile = false) => {
    setActionMsg(null);
    setSearchParams({ report: String(id) });
    if (scrollOnMobile && window.innerWidth <= 960) {
      requestAnimationFrame(() =>
        detailPaneRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }),
      );
    }
  };

  const make = (kind: 'weekly' | 'final') => {
    setActionMsg(null);
    setMinutesError(null);
    generate.mutate(kind, {
      onSuccess: (created) => {
        setTypeFilter('all');
        setSearchParams({ report: String(created.id) });
        setActionMsg('보고서를 만들었습니다');
      },
    });
  };

  const makeMinutes = (meetingId: number) => {
    if (makingMinutesFor !== null || generateMinutes.isPending) return;
    setMakingMinutesFor(meetingId);
    setMinutesError(null);
    setActionMsg(null);
    generateMinutes.mutate(meetingId, {
      onSuccess: (created) => {
        setTypeFilter('all');
        setSearchParams({ report: String(created.id) });
        setActionMsg('회의록을 만들었습니다');
      },
      onError: (err) => {
        setMinutesError(describeActionFailure('회의록 만들기', statusOf(err), detailOf(err)));
      },
      onSettled: () => {
        setMakingMinutesFor(null);
      },
    });
  };

  const contentTooNew = detail.data?.content ? tooNewToRender(detail.data.content) : false;

  const copyMarkdown = async () => {
    if (!detail.data?.content || contentTooNew) return;
    setCopyNote(null);
    setCopyError(null);
    const outcome = await copyText(toPlainText(detail.data.content), navigator.clipboard);
    if (copySucceeded(outcome)) {
      setCopyNote('보고서 전문을 클립보드에 복사했습니다');
    } else {
      setCopyError(describeCopy(outcome, '보고서'));
    }
  };

  const downloadMarkdown = () => {
    if (!detail.data?.content || contentTooNew) return;
    const text = toPlainText(detail.data.content);
    const blob = new Blob([text], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    const safeTitle = (detail.data.content.title || 'teamflow-report')
      .replace(/[\\/:*?"<>|]+/g, '-')
      .slice(0, 64);
    a.href = url;
    a.download = `${safeTitle}.md`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <AppShell
      title="보고서"
      projectId={pid}
      meta={
        <span className="meta-chips">
          <span className="meta-chip">
            총 <strong className="num">{reports.isSuccess ? allRows.length : '—'}</strong>건
          </span>
        </span>
      }
      actions={
        listError === null && reports.isSuccess ? (
          <div className="appbar__actions">
            <button
              type="button"
              className="btn btn--secondary btn--sm"
              disabled={generate.isPending}
              onClick={() => make('weekly')}
            >
              이번 주 보고서 만들기
            </button>
            <button
              type="button"
              className="btn btn--primary btn--sm"
              disabled={generate.isPending}
              onClick={() => make('final')}
            >
              최종 보고서 만들기
            </button>
          </div>
        ) : undefined
      }
    >
      <div className="panes tf-reports-panes">
        <section className="pane tf-reports-list-pane" aria-label="보고서 목록">
          <div className="pane__head">
            <h2 className="pane__title">만든 보고서</h2>
            <span className="pane__count">{reports.isSuccess ? rows.length : '—'}</span>
          </div>
          <div className="pane__body">
            {reports.isSuccess && allRows.length > 0 && (
              <div
                className="kboard-filters"
                style={{ padding: '0 0 var(--sp-3)', borderBottom: 0, background: 'transparent' }}
                role="group"
                aria-label="보고서 종류 필터"
              >
                {(
                  [
                    { id: 'all', label: `전체 (${allRows.length})` },
                    {
                      id: 'meeting_minutes',
                      label: `회의록 (${allRows.filter((r) => r.report_type === 'meeting_minutes').length})`,
                    },
                    {
                      id: 'weekly',
                      label: `주간 (${allRows.filter((r) => r.report_type === 'weekly').length})`,
                    },
                    {
                      id: 'final',
                      label: `최종 (${allRows.filter((r) => r.report_type === 'final').length})`,
                    },
                  ] as const
                ).map((chip) => (
                  <button
                    key={chip.id}
                    type="button"
                    className={`kboard-filter-chip${typeFilter === chip.id ? ' is-active' : ''}`}
                    aria-pressed={typeFilter === chip.id}
                    onClick={() => setTypeFilter(chip.id)}
                  >
                    {chip.label}
                  </button>
                ))}
              </div>
            )}
            {actionMsg !== null && (
              <p className="status-ok" role="status" style={{ marginBottom: 'var(--sp-3)' }}>
                {actionMsg}
              </p>
            )}
            {generate.isError && (
              <Problem>
                {describeActionFailure(
                  '보고서 만들기',
                  statusOf(generate.error),
                  detailOf(generate.error),
                )}
              </Problem>
            )}
            {minutesError !== null && <Problem>{minutesError}</Problem>}
            {listError !== null ? (
              <Problem>
                <span>{listError}</span>{' '}
                <button type="button" className="btn btn--ghost btn--sm" onClick={() => void reports.refetch()}>
                  다시 시도
                </button>
              </Problem>
            ) : reports.isPending ? (
              <p className="t13 muted">보고서 목록을 불러오는 중입니다…</p>
            ) : rows.length === 0 ? (
              <div className="empty">
                <p style={{ margin: '0 0 6px', fontWeight: 600 }}>
                  {allRows.length === 0 ? empty.what : '선택한 종류의 보고서가 없습니다'}
                </p>
                {allRows.length > 0 ? (
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    onClick={() => setTypeFilter('all')}
                  >
                    전체 보고서 보기
                  </button>
                ) : (
                  <>
                    <p className="t12 muted" style={{ margin: '0 0 4px' }}>{empty.why}</p>
                    <p className="t12 faint" style={{ margin: 0 }}>{empty.how}</p>
                  </>
                )}
              </div>
            ) : (
              <div className="tf-rep-list-cards">
                {rows.map((row) => {
                  const sub = subjectOf(row);
                  const isActive = row.id === selectedId;
                  return (
                    <button
                      key={row.id}
                      type="button"
                      className={`tf-rep-list-item${isActive ? ' is-active' : ''}`}
                      onClick={() => selectReport(row.id, true)}
                      aria-current={isActive ? 'true' : undefined}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px' }}>
                        <span className="tf-notice-kind">{describeReportType(row.report_type)}</span>
                        <span className="t12 faint num">{describeWhen(row)}</span>
                      </div>
                      {sub !== '' && <div className="tf-rep-list-item__title">{sub}</div>}
                    </button>
                  );
                })}
              </div>
            )}

            {meetingsWithoutMinutes.length > 0 && (
              <div style={{ marginTop: 'var(--sp-5)', paddingTop: 'var(--sp-4)', borderTop: '1px solid var(--c-line)' }}>
                <p className="t12 muted" style={{ margin: '0 0 var(--sp-2)', fontWeight: 600 }}>
                  회의록을 아직 안 만든 완료 회의 ({meetingsWithoutMinutes.length})
                </p>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                  {(showAllUnminuted ? meetingsWithoutMinutes : meetingsWithoutMinutes.slice(0, 5)).map(
                    (mt) => (
                      <div
                        key={mt.meeting_id}
                        style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }}
                      >
                        <span className="t12">{meetingLabel(mt.title, mt.meeting_id)}</span>
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          disabled={makingMinutesFor !== null}
                          onClick={() => void makeMinutes(mt.meeting_id)}
                        >
                          {makingMinutesFor === mt.meeting_id ? '생성 중…' : '회의록 만들기'}
                        </button>
                      </div>
                    ),
                  )}
                  {meetingsWithoutMinutes.length > 5 && (
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => setShowAllUnminuted((prev) => !prev)}
                    >
                      {showAllUnminuted
                        ? '5건만 보기'
                        : `외 ${meetingsWithoutMinutes.length - 5}건 더 보기`}
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        </section>

        <section ref={detailPaneRef} className="pane tf-reports-detail-pane" aria-label="보고서 본문">
          <div className="pane__head tf-no-print">
            <h2 className="pane__title">미리보기 & 내보내기</h2>
            {detail.data && (
              <div style={{ display: 'flex', gap: '6px', marginLeft: 'auto', flexWrap: 'wrap' }}>
                {detail.data.meeting_id !== null && (
                  <>
                    <Link
                      to={`/meeting/${detail.data.meeting_id}/review`}
                      className="btn btn--ghost btn--sm"
                    >
                      원본 회의 검토 보기 →
                    </Link>
                    <Link
                      to={`/meeting/${detail.data.meeting_id}/lobby`}
                      className="btn btn--ghost btn--sm"
                    >
                      회의 대기실 <span aria-hidden="true">→</span>
                    </Link>
                  </>
                )}
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  disabled={contentTooNew}
                  onClick={() => void copyMarkdown()}
                >
                  텍스트 복사
                </button>
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  disabled={contentTooNew}
                  onClick={downloadMarkdown}
                >
                  문서 파일 저장 (.md)
                </button>
                <button
                  type="button"
                  className="btn btn--secondary btn--sm"
                  disabled={contentTooNew}
                  onClick={() => window.print()}
                >
                  인쇄 / PDF 저장
                </button>
              </div>
            )}
          </div>
          <div className="pane__body">
            {copyNote !== null && (
              <p className="status-ok tf-no-print" role="status" style={{ marginBottom: 'var(--sp-3)' }}>
                {copyNote}
              </p>
            )}
            {copyError !== null && (
              <div className="tf-no-print" style={{ marginBottom: 'var(--sp-3)' }}>
                <Problem>{copyError}</Problem>
              </div>
            )}
            {listError !== null ? (
              <p className="t13 muted">보고서 목록을 불러오지 못해 미리보기를 열 수 없습니다.</p>
            ) : reports.isPending ? (
              <p className="t13 muted">보고서 목록을 확인하는 중입니다…</p>
            ) : selectedId === null ? (
              <div className="empty">목록에서 보고서를 선택하거나 상단에서 새 보고서를 만드세요.</div>
            ) : detailError !== null ? (
              <Problem>
                <span>{detailError}</span>{' '}
                <button type="button" className="btn btn--ghost btn--sm" onClick={() => void detail.refetch()}>
                  다시 시도
                </button>
              </Problem>
            ) : detail.isPending ? (
              <p className="t13 muted">보고서를 불러오는 중입니다…</p>
            ) : detail.data ? (
              <ReportContentBody content={detail.data.content} generatedAt={detail.data.generated_at} />
            ) : null}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
