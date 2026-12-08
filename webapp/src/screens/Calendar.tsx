import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { DatePicker } from '../components/DatePicker.tsx';
import { Picker } from '../components/Picker.tsx';
import { Problem } from '../components/Problem.tsx';
import { confirmAction } from '../components/ConfirmDialog.tsx';
import { detailOf, statusOf } from '../api/client.ts';
import { useCalendar, useChannels, usePreMeetingBrief, useScheduleMutations } from '../api/hooks.ts';
import { PreMeetingBriefCard } from '../components/PreMeetingBriefCard.tsx';
import {
  appHrefFor,
  canCancelMeeting,
  cancelMeetingConfirm,
  dayAriaLabel,
  dayOf,
  describeDate,
  describeKind,
  describeMonth,
  emptyNote,
  isOverdue,
  itemsInMonth,
  monthGrid,
  parseMonth,
  rangeFor,
  shiftMonth,
  WEEKDAYS,
} from '@lib/calendar/month.ts';
import {
  teamDateOf,
  teamDateTime,
  teamInstantOf,
  todayInTeamCalendar,
} from '@lib/time/calendar.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';

const TIME_SLOTS: string[] = Array.from({ length: 48 }, (_, i) => {
  const hh = String(Math.floor(i / 2)).padStart(2, '0');
  const mm = i % 2 === 0 ? '00' : '30';
  return `${hh}:${mm}`;
});

function currentYearMonth(today: string): { year: number; month: number } {
  return {
    year: Number(today.slice(0, 4)),
    month: Number(today.slice(5, 7)),
  };
}

function timePartOf(instant: string): string | null {
  const dt = teamDateTime(instant);
  if (dt === null) return null;
  return dt.split(' ')[1] ?? null;
}

export default function Calendar() {
  const params = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const projectId = Number(params['projectId']);
  const validProjectId = Number.isInteger(projectId) && projectId > 0 ? projectId : undefined;
  const today = todayInTeamCalendar();

  const at = useMemo(() => {
    const parsed = parseMonth(searchParams.get('month') ?? '');
    return parsed ?? currentYearMonth(today);
  }, [searchParams, today]);

  const setMonth = (next: { year: number; month: number }) => {
    const formatted = `${next.year}-${String(next.month).padStart(2, '0')}`;
    const sp = new URLSearchParams(searchParams);
    sp.set('month', formatted);
    setSearchParams(sp);
  };

  const range = useMemo(() => rangeFor(at.year, at.month), [at.year, at.month]);
  const cal = useCalendar(validProjectId, range.since, range.until);
  const preBrief = usePreMeetingBrief(validProjectId);
  const channelsQuery = useChannels(validProjectId);
  const voiceChannels = useMemo(
    () => (channelsQuery.data ?? []).filter((c) => c.kind === 'voice'),
    [channelsQuery.data],
  );
  const { schedule, reschedule, cancel } = useScheduleMutations(validProjectId);

  const [picked, setPicked] = useState<string | null>(null);
  const [focusedDate, setFocusedDate] = useState<string>(today);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [title, setTitle] = useState('');
  const [datePart, setDatePart] = useState<string | null>(today);
  const [timePart, setTimePart] = useState('10:00');
  const [voiceChannelId, setVoiceChannelId] = useState<string | null>(null);
  const [formProblem, setFormProblem] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const titleInputRef = useRef<HTMLInputElement | null>(null);
  const cellRefs = useRef(new Map<string, HTMLButtonElement>());
  const pendingFocusEdgeRef = useRef<'first' | 'last' | null>(null);

  const todayRef = useRef(today);
  todayRef.current = today;

  // FE-011: 자정 롤오버(today 변경) 시 작성 중 폼이 날아가지 않도록 프로젝트 전환 시에만 초기화한다.
  useEffect(() => {
    setPicked(null);
    setEditingId(null);
    setTitle('');
    setDatePart(todayRef.current);
    setTimePart('10:00');
    setVoiceChannelId(null);
    setFormProblem(null);
    setNotice(null);
  }, [validProjectId]);

  const cannotLoad =
    validProjectId === undefined
      ? describeLoadFailure('프로젝트', 404)
      : cal.error == null
        ? null
        : describeLoadFailure('일정', statusOf(cal.error));

  const cells = useMemo(
    () => monthGrid(at.year, at.month, cal.data ?? []),
    [at.year, at.month, cal.data],
  );
  const weeks = useMemo(() => {
    const rows: (typeof cells)[] = [];
    for (let i = 0; i < cells.length; i += 7) {
      rows.push(cells.slice(i, i + 7));
    }
    return rows;
  }, [cells]);
  const activeGridDate = useMemo(() => {
    if (cells.some((c) => c.date === focusedDate)) return focusedDate;
    if (picked !== null && cells.some((c) => c.date === picked)) return picked;
    if (cells.some((c) => c.date === today)) return today;
    return cells.find((c) => c.inMonth)?.date ?? cells[0]?.date ?? today;
  }, [cells, focusedDate, picked, today]);

  const pickedCell = useMemo(
    () => (picked === null ? null : (cells.find((c) => c.date === picked) ?? null)),
    [cells, picked],
  );
  const monthItems = useMemo(() => itemsInMonth(cells), [cells]);
  const listed = pickedCell !== null ? pickedCell.items : monthItems;
  const lateCount = monthItems.filter((item) => isOverdue(item, today)).length;
  const empty = useMemo(() => emptyNote(cells, pickedCell), [cells, pickedCell]);

  const timeOptions = useMemo(() => {
    const list = TIME_SLOTS.includes(timePart)
      ? TIME_SLOTS
      : [...TIME_SLOTS, timePart].sort();
    return list.map((slot) => ({ value: slot, label: slot }));
  }, [timePart]);

  const mutationPending = schedule.isPending || reschedule.isPending || cancel.isPending;

  const resetForm = () => {
    setEditingId(null);
    setTitle('');
    setDatePart(picked ?? today);
    setTimePart('10:00');
    setVoiceChannelId(null);
    setFormProblem(null);
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (mutationPending) return;
    setNotice(null);
    if (title.trim() === '') {
      setFormProblem('회의 이름을 입력해 주세요.');
      titleInputRef.current?.focus();
      return;
    }
    if (datePart === null) {
      setFormProblem('회의 날짜를 골라 주세요.');
      return;
    }
    const instant = teamInstantOf(`${datePart}T${timePart}`);
    if (instant === null) {
      setFormProblem('회의 날짜와 시각을 다시 확인해 주세요.');
      return;
    }
    setFormProblem(null);

    if (editingId !== null) {
      reschedule.mutate(
        { meetingId: editingId, title: title.trim(), at: instant },
        {
          onSuccess: () => {
            setNotice('회의 일정을 고쳤습니다.');
            resetForm();
          },
          onError: (err) => {
            setFormProblem(describeActionFailure('일정 고치기', statusOf(err), detailOf(err)));
          },
        },
      );
      return;
    }

    schedule.mutate(
      {
        title: title.trim(),
        at: instant,
        ...(voiceChannelId !== null ? { channel_id: Number(voiceChannelId) } : {}),
      },
      {
        onSuccess: () => {
          setNotice('회의 일정을 잡았습니다.');
          resetForm();
        },
        onError: (err) => {
          setFormProblem(describeActionFailure('일정 잡기', statusOf(err), detailOf(err)));
        },
      },
    );
  };

  const cancelBusyRef = useRef(false);
  const handleCancelMeeting = async (meetingId: number, itemTitle: string) => {
    if (mutationPending || cancelBusyRef.current) return;
    cancelBusyRef.current = true;
    try {
      const ok = await confirmAction({
        title: '일정 취소',
        message: cancelMeetingConfirm(itemTitle),
        confirmLabel: '일정 취소',
        tone: 'danger',
      });
      if (!ok) return;
      setFormProblem(null);
      setNotice(null);
      cancel.mutate(meetingId, {
        onSuccess: () => {
          if (editingId === meetingId) resetForm();
          setNotice('일정을 취소했습니다.');
        },
        onError: (err) => {
          setFormProblem(describeActionFailure('일정 취소', statusOf(err), detailOf(err)));
        },
      });
    } finally {
      cancelBusyRef.current = false;
    }
  };

  useEffect(() => {
    const edge = pendingFocusEdgeRef.current;
    if (edge === null) return;
    const inMonthCells = cells.filter((c) => c.inMonth);
    const target = edge === 'first' ? inMonthCells[0] : inMonthCells[inMonthCells.length - 1];
    if (!target) return;
    pendingFocusEdgeRef.current = null;
    setFocusedDate(target.date);
    requestAnimationFrame(() => cellRefs.current.get(target.date)?.focus());
  }, [at.year, at.month, cells]);

  const handleCellKeyDown = (e: React.KeyboardEvent, cellIndex: number) => {
    let targetIndex: number | null = null;
    if (e.key === 'ArrowRight') targetIndex = cellIndex + 1;
    else if (e.key === 'ArrowLeft') targetIndex = cellIndex - 1;
    else if (e.key === 'ArrowDown') targetIndex = cellIndex + 7;
    else if (e.key === 'ArrowUp') targetIndex = cellIndex - 7;
    else if (e.key === 'Home') targetIndex = cellIndex - (cellIndex % 7);
    else if (e.key === 'End') targetIndex = cellIndex + (6 - (cellIndex % 7));
    else if (e.key === 'PageUp') {
      e.preventDefault();
      pendingFocusEdgeRef.current = 'first';
      setMonth(shiftMonth(at.year, at.month, -1));
      setPicked(null);
      return;
    } else if (e.key === 'PageDown') {
      e.preventDefault();
      pendingFocusEdgeRef.current = 'first';
      setMonth(shiftMonth(at.year, at.month, 1));
      setPicked(null);
      return;
    }
    if (targetIndex === null) return;
    e.preventDefault();
    if (targetIndex < 0) {
      pendingFocusEdgeRef.current = 'last';
      setMonth(shiftMonth(at.year, at.month, -1));
      setPicked(null);
      return;
    }
    if (targetIndex >= cells.length) {
      pendingFocusEdgeRef.current = 'first';
      setMonth(shiftMonth(at.year, at.month, 1));
      setPicked(null);
      return;
    }
    const target = cells[targetIndex];
    if (target !== undefined) {
      setFocusedDate(target.date);
      requestAnimationFrame(() => cellRefs.current.get(target.date)?.focus());
    }
  };

  return (
    <AppShell
      title="일정"
      projectId={validProjectId}
      meta={
        <span className="meta-chips">
          <span className="meta-chip">
            이 달 일정 <strong className="num">{cannotLoad === null && cal.isSuccess ? monthItems.length : '—'}</strong>건
          </span>
          {cannotLoad === null && cal.isSuccess && lateCount > 0 && (
            <span className="meta-chip meta-chip--warn">
              지연 마감 <strong className="num">{lateCount}</strong>건
            </span>
          )}
        </span>
      }
      actions={
        <div className="appbar__actions">
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => {
              setMonth(shiftMonth(at.year, at.month, -1));
              setPicked(null);
            }}
          >
            <span aria-hidden="true">‹</span> 지난달
          </button>
          <button
            type="button"
            className="btn btn--secondary btn--sm"
            onClick={() => {
              setMonth(currentYearMonth(today));
              setPicked(today);
              setFocusedDate(today);
              if (editingId === null) setDatePart(today);
            }}
          >
            이번 달
          </button>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => {
              setMonth(shiftMonth(at.year, at.month, 1));
              setPicked(null);
            }}
          >
            다음달 <span aria-hidden="true">›</span>
          </button>
          {validProjectId !== undefined && (
            <a
              className="btn btn--ghost btn--sm"
              href={`/api/projects/${validProjectId}/calendar.ics`}
              download={`teamflow-project-${validProjectId}.ics`}
            >
              캘린더 파일 저장 (.ics)
            </a>
          )}
        </div>
      }
    >
      <div className="panes tf-cal-panes">
        {/* 왼쪽 — 월간 캘린더 격자 */}
        <section className="pane tf-cal-grid-pane">
          <div className="pane__head">
            <h2 className="pane__title">{describeMonth(at.year, at.month)}</h2>
            <span className="t12 muted">팀 달력 기준 (업무 마감일 · 예정·진행 회의)</span>
          </div>
          <div className="pane__body">
            {cannotLoad !== null ? (
              <Problem>
                <span>{cannotLoad}</span>{' '}
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => void cal.refetch()}
                >
                  다시 시도
                </button>
              </Problem>
            ) : cal.isPending ? (
              <p className="t13 muted">일정을 불러오는 중입니다…</p>
            ) : (
              <div className="tf-cal-grid" role="grid" aria-label={describeMonth(at.year, at.month)}>
                <div role="row" className="tf-cal-row">
                  {WEEKDAYS.map((wd) => (
                    <div key={wd} className="tf-cal-wd" role="columnheader">
                      {wd}
                    </div>
                  ))}
                </div>
                {weeks.map((week, wIdx) => (
                  <div key={week[0]?.date ?? wIdx} role="row" className="tf-cal-row">
                    {week.map((cell, dIdx) => {
                      const cellIndex = wIdx * 7 + dIdx;
                      const isToday = cell.date === today;
                      const isPicked = cell.date === picked;
                      const cellLateCount = cell.items.filter((item) => isOverdue(item, today)).length;
                      const hasLate = cellLateCount > 0;
                      const badgeLabel = hasLate
                        ? cellLateCount === cell.items.length
                          ? `지연 ${cellLateCount}`
                          : `${cell.items.length} · 지연 ${cellLateCount}`
                        : `${cell.items.length}건`;
                      return (
                        <div key={cell.date} role="gridcell" className="tf-cal-gridcell">
                          <button
                            ref={(el) => {
                              if (el) cellRefs.current.set(cell.date, el);
                              else cellRefs.current.delete(cell.date);
                            }}
                            type="button"
                            tabIndex={cell.date === activeGridDate ? 0 : -1}
                            className={`tf-cal-cell${cell.inMonth ? '' : ' is-out'}${isToday ? ' is-today' : ''}${isPicked ? ' is-picked' : ''}${hasLate ? ' has-late' : ''}`}
                            aria-label={dayAriaLabel(cell, today)}
                            aria-pressed={isPicked}
                            aria-current={isToday ? 'date' : undefined}
                            onFocus={() => setFocusedDate(cell.date)}
                            onKeyDown={(e) => handleCellKeyDown(e, cellIndex)}
                            onClick={() => {
                              setFocusedDate(cell.date);
                              setPicked((prev) => (prev === cell.date ? null : cell.date));
                              if (editingId === null) setDatePart(cell.date);
                            }}
                          >
                            <span className="tf-cal-cell__top">
                              <span className="tf-cal-cell__num num">{cell.day}</span>
                              {isToday && <span className="tf-cal-cell__today">오늘</span>}
                            </span>
                            {cell.items.length > 0 && (
                              <span
                                className={`tf-cal-cell__badge num${hasLate && cell.inMonth ? ' is-late' : ''}${cell.inMonth ? '' : ' is-out-badge'}`}
                              >
                                {badgeLabel}
                              </span>
                            )}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                ))}
              </div>
            )}
          </div>
        </section>

        {/* 오른쪽 — 선택한 날 / 이 달 목록 + 회의 일정 잡기·고치기 */}
        <section className="pane tf-cal-side-pane">
          <div className="pane__head">
            <h2 className="pane__title">
              {pickedCell === null
                ? '이 달에 있는 일'
                : pickedCell.inMonth
                  ? `${pickedCell.day}일에 있는 일`
                  : `${describeDate(pickedCell.date)}에 있는 일`}
            </h2>
            {pickedCell !== null && (
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                style={{ marginLeft: 'auto' }}
                onClick={() => setPicked(null)}
              >
                이 달 전체 보기
              </button>
            )}
          </div>
          <div className="pane__body">
            {validProjectId !== undefined && (
              <PreMeetingBriefCard
                projectId={validProjectId}
                brief={preBrief.data}
                compact
              />
            )}
            {cannotLoad === null && cal.isSuccess && (
              <>
                {listed.length === 0 ? (
                  <div className="empty" style={{ marginBottom: 'var(--sp-5)' }}>
                    <p style={{ margin: '0 0 6px', fontWeight: 600 }}>{empty.what}</p>
                    <p className="t12 muted" style={{ margin: '0 0 4px' }}>{empty.why}</p>
                    <p className="t12 faint" style={{ margin: 0 }}>{empty.how}</p>
                  </div>
                ) : (
                  <ul className="tf-cal-list">
                    {listed.map((thing, idx) => {
                      const target = validProjectId !== undefined ? appHrefFor(thing, validProjectId) : null;
                      const late = isOverdue(thing, today);
                      const isMeeting = thing.kind === 'meeting_planned' || thing.kind === 'meeting_held';
                      const showDone = !isMeeting && thing.done;
                      const meetingTime = isMeeting ? timePartOf(thing.at) : null;
                      return (
                        <li
                          key={`${thing.kind}-${thing.task_id ?? 0}-${thing.meeting_id ?? 0}-${idx}`}
                          className={`tf-cal-item${late ? ' is-late' : ''}${showDone ? ' is-done' : ''}`}
                        >
                          <div className="tf-cal-item__meta">
                            <span className="num t12 muted">
                              {dayOf(thing)}
                              {meetingTime !== null ? ` ${meetingTime}` : ''}
                            </span>
                            <span className={`tf-notice-kind${late ? ' is-urgent' : ''}`}>
                              {describeKind(thing.kind)}
                            </span>
                            {showDone && <span className="dc-badge dc-badge--ok">완료</span>}
                            {late && <span className="tf-cal-late-tag">지연</span>}
                            {thing.channel_name && (
                              <span className="t12 muted">음성 · {thing.channel_name}</span>
                            )}
                            {thing.who !== null && <span className="t12 muted">{thing.who}</span>}
                          </div>
                          <div className="tf-cal-item__main">
                            {target !== null ? (
                              <Link to={target} className="tf-cal-item__link">
                                {thing.title}
                              </Link>
                            ) : (
                              <span className="tf-cal-item__title">{thing.title}</span>
                            )}
                            {canCancelMeeting(thing) && thing.meeting_id !== null && (
                              <div className="tf-row-actions">
                                <button
                                  type="button"
                                  className="btn btn--ghost btn--sm"
                                  disabled={mutationPending}
                                  onClick={() => {
                                    setEditingId(thing.meeting_id);
                                    setTitle(thing.title);
                                    const d = teamDateOf(thing.at);
                                    const t = timePartOf(thing.at);
                                    setDatePart(d);
                                    setTimePart(t ?? '10:00');
                                    setFormProblem(null);
                                    setNotice(null);
                                    titleInputRef.current?.focus();
                                  }}
                                >
                                  수정
                                </button>
                                <button
                                  type="button"
                                  className="btn btn--ghost btn--sm"
                                  disabled={mutationPending}
                                  onClick={() => handleCancelMeeting(thing.meeting_id!, thing.title)}
                                >
                                  일정 취소
                                </button>
                              </div>
                            )}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}

                <div className="tf-cal-form-card">
                  <h3 className="sec__title" style={{ marginTop: 0 }}>
                    {editingId !== null ? '회의 일정 수정' : '새 회의 일정 잡기'}
                  </h3>
                  <p className="t12 muted" style={{ margin: '0 0 var(--sp-3)' }}>
                    일정만 등록되며 녹음은 회의 시작 시 동의 후 진행됩니다.
                  </p>
                  {formProblem !== null && <Problem>{formProblem}</Problem>}
                  {notice !== null && (
                    <p className="status-ok t13" role="status" style={{ margin: '0 0 var(--sp-3)' }}>
                      {notice}
                    </p>
                  )}
                  <form className="tf-cal-form" noValidate onSubmit={handleSubmit}>
                    <label className="field">
                      <span className="field__label">회의 이름</span>
                      <input
                        ref={titleInputRef}
                        type="text"
                        className="input"
                        maxLength={200}
                        placeholder="예: 2주차 스프린트 점검"
                        value={title}
                        onChange={(e) => setTitle(e.target.value)}
                      />
                    </label>
                    <div className="tf-cal-form__row">
                      <div className="field" style={{ flex: '1 1 160px' }}>
                        <label className="field__label" htmlFor="cal-meeting-date">
                          날짜 (팀 달력)
                        </label>
                        <DatePicker
                          id="cal-meeting-date"
                          value={datePart}
                          onChange={setDatePart}
                          ariaLabel="회의 날짜"
                        />
                      </div>
                      <div className="field" style={{ flex: '0 0 120px' }}>
                        <label className="field__label" htmlFor="cal-meeting-time">
                          시각
                        </label>
                        <Picker
                          id="cal-meeting-time"
                          value={timePart}
                          allowEmpty={false}
                          onChange={(next) => {
                            if (next !== null) setTimePart(next);
                          }}
                          options={timeOptions}
                          emptyLabel="10:00"
                          ariaLabel="회의 시각"
                        />
                      </div>
                    </div>
                    {editingId === null && voiceChannels.length > 0 && (
                      <div className="field">
                        <label className="field__label" htmlFor="cal-voice-channel">
                          음성 채널 연결 (선택)
                        </label>
                        <Picker
                          id="cal-voice-channel"
                          value={voiceChannelId}
                          onChange={setVoiceChannelId}
                          options={voiceChannels.map((c) => ({
                            value: String(c.id),
                            label: `${c.name} (음성)`,
                          }))}
                          emptyLabel="연결 안 함"
                          ariaLabel="연결할 음성 채널"
                        />
                      </div>
                    )}
                    <div className="tf-row-actions">
                      <button type="submit" className="btn btn--primary btn--sm" disabled={mutationPending}>
                        {mutationPending
                          ? '저장 중…'
                          : editingId !== null
                            ? '일정 고치기'
                            : '일정 잡기'}
                      </button>
                      {editingId !== null && (
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          disabled={mutationPending}
                          onClick={resetForm}
                        >
                          고치기 취소
                        </button>
                      )}
                    </div>
                  </form>
                </div>
              </>
            )}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
