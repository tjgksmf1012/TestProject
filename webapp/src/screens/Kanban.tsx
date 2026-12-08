import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import * as Menu from '@radix-ui/react-dropdown-menu';
import * as Dialog from '@radix-ui/react-dialog';
import { AppShell } from '../components/AppShell.tsx';
import { DiscordSelect } from '../components/SettingsModal.tsx';
import { DatePicker } from '../components/DatePicker.tsx';
import { Chain } from '../components/Chain.tsx';
import { Why } from '../components/Why.tsx';
import { useMe, useMembers, useTaskMutations, useTasks, useTimeline } from '../api/hooks.ts';
import {
  isOverdue,
  moveDirection,
  nextStatuses,
  statusPatch,
  summarize,
  taskWarnings,
  toColumns,
  describeStatus,
  countText,
  describeLinkState,
  describePull,
  sortLinks,
  type Task,
  MANUAL_TASK_BADGE,
  emptyBoardLine,
  unknownOriginNote,
} from '@lib/kanban/board.ts';
import { canDropOn, dragPayload, draggedTaskId, TASK_DRAG_TYPE } from '@lib/kanban/dnd.ts';
import { labelInList } from '@lib/people/labels.ts';
import {
  PRIORITIES,
  PRIORITY_DEFAULT,
  describePriority,
  priorityChoices,
  priorityTone,
  showsBadge,
} from '@lib/kanban/priority.ts';
import { assigneeText, splitNote, toggled, type Person } from '@lib/kanban/assignees.ts';
import { deleteTaskConfirm } from '@lib/project/roles.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';
import { ApiError, detailOf, statusOf } from '../api/client.ts';
import { todayInTeamCalendar } from '@lib/time/calendar.ts';
import { withJosa } from '@lib/text/josa.ts';
import { Problem } from '../components/Problem.tsx';
import { confirmAction } from '../components/ConfirmDialog.tsx';
import { meetingLabel } from '@lib/ui/naming.ts';
import { timelineRows } from '@lib/review/timeline.ts';

function githubPullHref(repo: string, number: number | null): string | null {
  if (!/^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/.test(repo)) return null;
  return number !== null ? `https://github.com/${repo}/pull/${number}` : `https://github.com/${repo}`;
}

// 칸반 — 카드에서 버튼을 걷어내고 드래그 + ⋯ 메뉴 + 숫자 키로 (지시서 기타-6 §칸반).
//
// 회의 출처 칩은 인디고("근거 있음")이고 검토 화면으로 이어집니다 —
// 근거 번호만 주고 볼 자리를 안 주는 것이 이 저장소의 대표 실패 ③입니다.

function Card({
  task,
  allTasks,
  statuses,
  people,
  assignablePeople,
  onMove,
  onToggleAssignee,
  onPriority,
  onEdit,
  onDelete,
  onPreviewEvidence,
  focused,
}: {
  task: Task;
  allTasks: readonly Task[];
  statuses: string[];
  people: Person[];
  assignablePeople: Person[];
  onMove: (task: Task, to: string) => void;
  onToggleAssignee: (task: Task, userId: number) => void;
  onPriority: (task: Task, priority: number) => void;
  onEdit: (task: Task) => void;
  onDelete: (task: Task) => void;
  onPreviewEvidence?: (task: Task) => void;
  focused?: boolean;
}) {
  const today = todayInTeamCalendar();
  const warnings = taskWarnings(task, today);
  const overdue = isOverdue(task, today);
  const others = nextStatuses(task, statuses);
  const split = splitNote(task.assignee_ids);
  const menuPeople: Array<Person & { former?: boolean }> = [
    ...assignablePeople,
    ...people
      .filter(
        (p) =>
          task.assignee_ids.includes(p.user_id) &&
          !assignablePeople.some((c) => c.user_id === p.user_id),
      )
      .map((p) => ({ ...p, former: true })),
  ];

  // 카드 포커스 후 1~4 키 — 접근성 경로. Radix 포털 메뉴·입력칸 내부 및 단축키 조합은 가로채지 않습니다.
  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.target !== e.currentTarget) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const n = Number(e.key);
    if (!Number.isInteger(n) || n < 1 || n > statuses.length) return;
    const to = statuses[n - 1];
    if (to !== undefined && canDropOn(task, to, statuses)) {
      e.preventDefault();
      onMove(task, to);
    }
  };

  return (
    <article
      id={`task-${task.id}`}
      className={`kcard${focused ? ' kcard--focused' : ''}`}
      tabIndex={0}
      draggable
      onDragStart={(e) => {
        e.dataTransfer.setData(TASK_DRAG_TYPE, dragPayload(task.id));
        e.dataTransfer.effectAllowed = 'move';
      }}
      onKeyDown={onKeyDown}
      aria-label={`${task.title} — ${describeStatus(task.status)}. 1~${statuses.length} 키로 이동`}
    >
      <div className="kcard__top">
        <span className="kcard__marker num">{task.marker.replace(/^TASK-/, '#')}</span>
        {showsBadge(task.priority) && (
          <span className={`kprio kprio--${priorityTone(task.priority)}`}>
            {describePriority(task.priority)}
          </span>
        )}
        {task.origin === null && (
          <span className="kmanual" title={unknownOriginNote()}>
            {MANUAL_TASK_BADGE}
          </span>
        )}
        <div className="kcard__spacer" />
        <Why about={task.title} lines={warnings} />
        <Menu.Root>
          <Menu.Trigger asChild>
            <button type="button" className="kcard__menu-btn" aria-label={`${task.title} 메뉴`}>
              ⋯
            </button>
          </Menu.Trigger>
          <Menu.Portal>
            <Menu.Content className="menu" align="end">
              {others.map((to) => (
                <Menu.Item
                  key={to}
                  className="menu__item"
                  onSelect={() => onMove(task, to)}
                >
                  {moveDirection(task.status, to, statuses) === 'forward' ? '→' : '←'}{' '}
                  {withJosa(describeStatus(to), '으로로')}
                  <span className="menu__kbd">{statuses.indexOf(to) + 1}</span>
                </Menu.Item>
              ))}
              <div className="menu__sep" />
              {menuPeople.map((person) => (
                <Menu.Item
                  key={person.user_id}
                  className="menu__item"
                  onSelect={() => onToggleAssignee(task, person.user_id)}
                >
                  {task.assignee_ids.includes(person.user_id) ? '✓ ' : ''}
                  {labelInList(person, people)}
                  {person.former ? ' (나감 · 해제)' : ''}
                </Menu.Item>
              ))}
              <div className="menu__sep" />
              {priorityChoices(task.priority).map((choice) => (
                <Menu.Item
                  key={choice.value}
                  className="menu__item"
                  onSelect={() => onPriority(task, choice.value)}
                >
                  {choice.current ? '✓ ' : ''}
                  {choice.label}
                </Menu.Item>
              ))}
              <div className="menu__sep" />
              <Menu.Item
                className="menu__item"
                onSelect={() => onEdit(task)}
              >
                <span aria-hidden="true">✏️</span> 제목·마감 수정
              </Menu.Item>
              <div className="menu__sep" />
              <Menu.Item
                className="menu__item menu__item--danger"
                onSelect={() => onDelete(task)}
              >
                지우기
              </Menu.Item>
            </Menu.Content>
          </Menu.Portal>
        </Menu.Root>
      </div>
      <div className="kcard__title">{task.title}</div>
      <div className="kcard__meta">
        <span className="kcard__assignee">
          <span className={`kcard__avatar${task.assignee_ids.length === 0 ? ' kcard__avatar--empty' : ''}`} aria-hidden="true">
            {task.assignee_ids.length > 0 ? (
              assigneeText(task.assignee_ids, people).slice(0, 1)
            ) : (
              <svg width="11" height="11" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
                <circle cx="8" cy="5.5" r="2.7" />
                <path d="M3 13.5c0-2.5 2.2-4 5-4s5 1.5 5 4" strokeLinecap="round" />
              </svg>
            )}
          </span>
          <span>{task.assignee_ids.length > 0 ? assigneeText(task.assignee_ids, people) : '미지정'}</span>
        </span>
        {split !== null && (
          <span className="t11 muted" title={split}>
            공동 배분 (1/{task.assignee_ids.length})
          </span>
        )}
        {(task.start_date != null || task.deadline !== null) && (
          <span className={`kcard__date num${overdue ? ' is-overdue' : ''}`}>
            {task.start_date != null && task.deadline !== null
              ? `${task.start_date} ~ ${task.deadline}`
              : task.deadline ?? `시작 ${task.start_date}`}
            {overdue && <span className="kcard__late">지남</span>}
          </span>
        )}
        {(task.blocked_by ?? []).length > 0 && (() => {
          const blockers = (task.blocked_by ?? []).map((id) => ({
            id,
            ref: allTasks.find((t) => t.id === id),
          }));
          const waiting = blockers.filter((b) => b.ref?.status !== 'done');
          const detailText = blockers
            .map((b) =>
              b.ref
                ? `${b.ref.marker.replace(/^TASK-/, '#')} ${b.ref.title} (${describeStatus(b.ref.status)})`
                : `#${b.id}`,
            )
            .join(' · ');
          return (
            <span
              className={`kcard__prereq${waiting.length > 0 ? ' kcard__prereq--waiting' : ' kcard__prereq--clear'}`}
              title={detailText}
            >
              {waiting.length > 0
                ? `대기 선행 ${waiting.map((b) => b.ref?.marker.replace(/^TASK-/, '#') ?? `#${b.id}`).join(', ')}`
                : `선행 완료 (${blockers.length}건)`}
            </span>
          );
        })()}
      </div>
      {(task.origin !== null || (task.github ?? []).length > 0) && (
      <div className="kcard__foot">
        {task.origin !== null && (
          <Chain
            links={[
              {
                label: '근거',
                value: String(task.origin.evidence_utterance_ids.length),
                to: `/meeting/${task.origin.meeting_id}/review`,
                hint: `${meetingLabel(task.origin.meeting_title, task.origin.meeting_id)}에서 나온 업무입니다 — 근거 발언 보기`,
              },
            ]}
          />
        )}
        {task.origin !== null && onPreviewEvidence && (
          <button
            type="button"
            className="kcard__preview-btn"
            title="페이지 이동 없이 회의 맥락 미리보기"
            onClick={(e) => {
              e.stopPropagation();
              onPreviewEvidence(task);
            }}
          >
            <span aria-hidden="true">🔍</span> 미리보기
          </button>
        )}
        {(task.github ?? []).length > 0 && (() => {
          const linkHint = describeLinkState(task);
          void linkHint;
          const sortedPulls = sortLinks(task.github);
          const first = sortedPulls[0];
          if (!first) return null;
          const firstHref = githubPullHref(first.repo, first.number);
          return (
            <>
              {firstHref !== null && (
                <a
                  href={firstHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="kcard__pr-link num"
                  title={`${describePull(first)} — PR 열기`}
                  onClick={(e) => e.stopPropagation()}
                >
                  ↗ {first.number !== null ? `#${first.number}` : first.repo}
                </a>
              )}
              <Why
                about={`${task.title}에 붙은 PR`}
                countsAs="건"
                lines={sortedPulls.map(
                  (link) =>
                    `${link.confirmed ? '확정' : '추정'} · ${describePull(link)}` +
                    (link.why ? ` — ${link.why}` : ''),
                )}
              />
            </>
          );
        })()}
      </div>
      )}
    </article>
  );
}

type QuickFilter = 'all' | 'mine' | 'meeting' | 'manual' | 'overdue' | 'unassigned';

function parseQuickFilter(raw: string | null): QuickFilter {
  if (
    raw === 'mine' ||
    raw === 'meeting' ||
    raw === 'manual' ||
    raw === 'overdue' ||
    raw === 'unassigned'
  ) {
    return raw;
  }
  return 'all';
}

export default function Kanban() {
  const params = useParams();
  const [searchParams] = useSearchParams();
  const rawProjectId = Number(params['projectId']);
  const validProjectId = Number.isInteger(rawProjectId) && rawProjectId > 0 ? rawProjectId : undefined;
  const projectId = rawProjectId;
  const taskParam = Number(searchParams.get('task'));
  const focusedTaskId = Number.isInteger(taskParam) && taskParam > 0 ? taskParam : null;
  const assigneeParam = Number(searchParams.get('assignee'));
  const urlAssignee = Number.isInteger(assigneeParam) && assigneeParam > 0 ? assigneeParam : null;
  const board = useTasks(validProjectId);
  const { data: me } = useMe();
  const cannotLoad =
    validProjectId === undefined
      ? describeLoadFailure('칸반', 404)
      : board.error == null
        ? null
        : describeLoadFailure('칸반', board.error instanceof ApiError ? board.error.status : null);
  const membersQuery = useMembers(validProjectId);
  const { createTask, patchTask, setAssignees, deleteTask } = useTaskMutations(projectId);
  const [overCol, setOverCol] = useState<string | null>(null);
  const [selectedAssignee, setSelectedAssignee] = useState<number | null>(urlAssignee);
  const [quickFilter, setQuickFilter] = useState<QuickFilter>(() =>
    parseQuickFilter(searchParams.get('filter')),
  );
  const [searchTerm, setSearchTerm] = useState('');
  const [priorityFilter, setPriorityFilter] = useState<string>('');

  useEffect(() => {
    setSelectedAssignee(urlAssignee);
    setQuickFilter(parseQuickFilter(searchParams.get('filter')));
    setSearchTerm('');
    setPriorityFilter('');
  }, [projectId, urlAssignee, searchParams]);

  // 새 업무 만들기 모달
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [newTitle, setNewTitle] = useState('');
  const [newStatus, setNewStatus] = useState('todo');
  const [newPriority, setNewPriority] = useState<number>(PRIORITY_DEFAULT);
  const [newStartDate, setNewStartDate] = useState('');
  const [newDeadline, setNewDeadline] = useState('');
  const [newAssignees, setNewAssignees] = useState<number[]>([]);
  const [newBlockedBy, setNewBlockedBy] = useState<number[]>([]);
  const [createTitleError, setCreateTitleError] = useState<string | null>(null);

  // 업무 수정 모달
  const [editingTask, setEditingTask] = useState<Task | null>(null);
  const [editTitle, setEditTitle] = useState('');
  const [editStatus, setEditStatus] = useState('todo');
  const [editPriority, setEditPriority] = useState<number>(PRIORITY_DEFAULT);
  const [editAssignees, setEditAssignees] = useState<number[]>([]);
  const [editDeadlineReason, setEditDeadlineReason] = useState('');
  const [editTitleError, setEditTitleError] = useState<string | null>(null);
  const [previewEvidenceTask, setPreviewEvidenceTask] = useState<Task | null>(null);
  const previewTimeline = useTimeline(previewEvidenceTask?.origin?.meeting_id);
  const [editStartDate, setEditStartDate] = useState('');
  const [editDeadline, setEditDeadline] = useState('');
  const [editBlockedBy, setEditBlockedBy] = useState<number[]>([]);

  const statuses = board.data?.statuses ?? [];
  const tasks = board.data?.tasks ?? [];
  const today = todayInTeamCalendar();
  const known = board.data !== undefined;
  const currentPeople: Person[] = (membersQuery.data ?? []).map((m) => ({
    user_id: m.user_id,
    name: m.name,
  }));
  const formerPeople: Person[] = (board.data?.former_assignees ?? []).map((f) => ({
    user_id: f.user_id,
    name: f.name,
  }));
  const people: Person[] = [
    ...currentPeople,
    ...formerPeople.filter((f) => !currentPeople.some((c) => c.user_id === f.user_id)),
  ];
  const assigneeFiltered = useMemo(
    () =>
      selectedAssignee === null
        ? tasks
        : tasks.filter((t) => t.assignee_ids.includes(selectedAssignee)),
    [tasks, selectedAssignee],
  );
  const filteredTasks = useMemo(() => {
    const needle = searchTerm.trim().toLowerCase();
    return assigneeFiltered.filter((t) => {
      if (quickFilter === 'mine' && !(me != null && t.assignee_ids.includes(me.user_id))) return false;
      if (quickFilter === 'meeting' && t.origin === null) return false;
      if (quickFilter === 'manual' && t.origin !== null) return false;
      if (quickFilter === 'overdue' && !isOverdue(t, today)) return false;
      if (quickFilter === 'unassigned' && t.assignee_ids.length > 0) return false;
      if (priorityFilter !== '' && String(t.priority) !== priorityFilter) return false;
      if (
        needle !== '' &&
        !t.title.toLowerCase().includes(needle) &&
        !t.marker.toLowerCase().includes(needle)
      ) {
        return false;
      }
      return true;
    });
  }, [assigneeFiltered, quickFilter, priorityFilter, searchTerm, me, today]);
  const columns = toColumns(filteredTasks, statuses);
  const s = summarize(tasks, today);
  const quickSummary = summarize(assigneeFiltered, today);
  const hasActiveFilter =
    selectedAssignee !== null ||
    quickFilter !== 'all' ||
    priorityFilter !== '' ||
    searchTerm.trim() !== '';
  const openCreateModal = (defaultStatus = 'todo') => {
    setNewStatus(statuses.includes(defaultStatus) ? defaultStatus : (statuses[0] ?? 'todo'));
    setNewBlockedBy([]);
    setCreateTitleError(null);
    createTask.reset();
    setShowCreateModal(true);
  };
  const createDateProblem =
    newStartDate !== '' && newDeadline !== '' && newStartDate > newDeadline
      ? '마감일은 시작일 이후여야 합니다'
      : null;
  const editDateProblem =
    editStartDate !== '' && editDeadline !== '' && editStartDate > editDeadline
      ? '마감일은 시작일 이후여야 합니다'
      : null;

  /* 어느 일이 실패했는지에 따라 **할 말이 다릅니다** — 담당자를 못 바꾼
     것과 업무를 못 지운 것은 다른 사실입니다. 판단·문구는 `@lib`. */
  const failed =
    createTask.error != null
      ? {
          what: '새 업무 만들기',
          status: statusOf(createTask.error),
          detail: detailOf(createTask.error),
        }
      : patchTask.error != null
        ? {
            what: '업무 바꾸기',
            status: statusOf(patchTask.error),
            detail: detailOf(patchTask.error),
          }
        : setAssignees.error != null
          ? {
              what: '담당자 바꾸기',
              status: statusOf(setAssignees.error),
              detail: detailOf(setAssignees.error),
            }
          : deleteTask.error != null
            ? {
                what: '업무 지우기',
                status: statusOf(deleteTask.error),
                detail: detailOf(deleteTask.error),
              }
            : null;

  const move = (task: Task, to: string) => {
    patchTask.mutate({ taskId: task.id, patch: statusPatch(to) });
  };
  const toggleAssignee = (task: Task, userId: number) => {
    setAssignees.mutate({ taskId: task.id, userIds: toggled(task.assignee_ids, userId) });
  };
  const setPriority = (task: Task, priority: number) => {
    patchTask.mutate({ taskId: task.id, patch: { priority } });
  };
  const remove = async (task: Task) => {
    const ok = await confirmAction({
      title: '업무 삭제',
      message: deleteTaskConfirm(task.title),
      confirmLabel: '삭제',
      tone: 'danger',
    });
    if (ok) deleteTask.mutate(task.id);
  };
  const startEdit = (task: Task) => {
    setEditingTask(task);
    setEditTitle(task.title);
    setEditStatus(task.status);
    setEditPriority(task.priority);
    setEditAssignees(task.assignee_ids);
    setEditStartDate(task.start_date ?? '');
    setEditDeadline(task.deadline ?? '');
    setEditDeadlineReason('');
    setEditBlockedBy(task.blocked_by ?? []);
    setEditTitleError(null);
    patchTask.reset();
    setAssignees.reset();
  };

  const [activeMobileCol, setActiveMobileCol] = useState<string>('todo');
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);
  const scrolledTaskRef = useRef<number | null>(null);
  const activeFilterCount =
    (selectedAssignee !== null ? 1 : 0) +
    (quickFilter !== 'all' ? 1 : 0) +
    (priorityFilter !== '' ? 1 : 0) +
    (searchTerm.trim() !== '' ? 1 : 0);

  useEffect(() => {
    if (!board.isSuccess || focusedTaskId === null) return;
    if (scrolledTaskRef.current === focusedTaskId) return;
    const target = tasks.find((t) => t.id === focusedTaskId);
    if (target === undefined) return;
    scrolledTaskRef.current = focusedTaskId;
    setActiveMobileCol(target.status);
    requestAnimationFrame(() => {
      document.getElementById(`task-${target.id}`)?.scrollIntoView({
        behavior: 'smooth',
        block: 'center',
        inline: 'center',
      });
    });
  }, [board.isSuccess, focusedTaskId, tasks]);

  const createTitleRef = useRef<HTMLInputElement | null>(null);
  const editTitleRef = useRef<HTMLInputElement | null>(null);

  const handleCreateTask = (e: React.FormEvent) => {
    e.preventDefault();
    if (createTask.isPending) return;
    if (!newTitle.trim()) {
      setCreateTitleError('업무 제목을 입력해 주세요');
      createTitleRef.current?.focus();
      return;
    }
    if (createDateProblem !== null) return;
    setCreateTitleError(null);
    createTask.mutate(
      {
        title: newTitle.trim(),
        status: newStatus,
        priority: newPriority,
        start_date: newStartDate ? newStartDate : null,
        deadline: newDeadline ? newDeadline : null,
        assignee_ids: newAssignees,
        blocked_by: newBlockedBy,
      },
      {
        onSuccess: () => {
          setShowCreateModal(false);
          setNewTitle('');
          setNewStatus('todo');
          setNewPriority(PRIORITY_DEFAULT);
          setNewStartDate('');
          setNewDeadline('');
          setNewAssignees([]);
          setNewBlockedBy([]);
          setCreateTitleError(null);
        },
      }
    );
  };

  const handleSaveEdit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editingTask || patchTask.isPending || setAssignees.isPending) return;
    if (!editTitle.trim()) {
      setEditTitleError('업무 제목을 입력해 주세요');
      editTitleRef.current?.focus();
      return;
    }
    if (editDateProblem !== null) return;
    setEditTitleError(null);
    const deadlineChanged = (editDeadline || null) !== (editingTask.deadline ?? null);
    const patch: Record<string, string | number | number[] | null> = {
      title: editTitle.trim(),
      status: editStatus,
      priority: editPriority,
      start_date: editStartDate ? editStartDate : null,
      deadline: editDeadline ? editDeadline : null,
      blocked_by: editBlockedBy,
    };
    if (deadlineChanged && editDeadlineReason.trim() !== '') {
      patch['reason'] = editDeadlineReason.trim();
    }
    const assigneesChanged =
      editAssignees.length !== editingTask.assignee_ids.length ||
      editAssignees.some((id) => !editingTask.assignee_ids.includes(id));
    try {
      const updated = await patchTask.mutateAsync({ taskId: editingTask.id, patch });
      // FE-014: 1단계 저장 성공 후 2단계(담당자) 실패 시 재시도에서 오래된 스냅샷을 쓰지 않도록 동기화
      setEditingTask((prev) => (prev ? { ...prev, ...updated } : prev));
      if (assigneesChanged) {
        await setAssignees.mutateAsync({ taskId: editingTask.id, userIds: editAssignees });
      }
      setEditingTask(null);
      setEditTitleError(null);
    } catch {
      // 오류는 patchTask.error / setAssignees.error 로 모달 안에 표시됩니다.
    }
  };

  return (
    <AppShell
      title="칸반"
      actions={
        cannotLoad === null && board.isSuccess ? (
          <div className="kboard-actions">
            <div style={{ minWidth: '176px' }}>
              <DiscordSelect
                compact
                ariaLabel="담당자별 필터"
                value={selectedAssignee !== null ? String(selectedAssignee) : ''}
                onChange={(val) => setSelectedAssignee(val ? Number(val) : null)}
                options={[
                  { value: '', label: `담당자: 전체 (업무 ${tasks.length}건)` },
                  ...people.map((p) => {
                    const count = tasks.filter((t) => t.assignee_ids.includes(p.user_id)).length;
                    return {
                      value: String(p.user_id),
                      label: `${p.name} (${count})`,
                    };
                  }),
                ]}
              />
            </div>
            <button
              type="button"
              className="btn btn--primary btn--sm"
              onClick={() => openCreateModal('todo')}
            >
              + 새 업무
            </button>
          </div>
        ) : undefined
      }
      meta={
        <span className="meta-chips">
          <span className="meta-chip">
            회의 출처 <strong>{countText(known ? s.fromMeetings : null)}</strong>
          </span>
          <span className="meta-chip">
            지연 <strong>{countText(known ? s.overdue : null)}</strong>
          </span>
        </span>
      }
    >
      {cannotLoad === null && tasks.length > 0 && (
        <div className="tf-kanban-mobile-bar">
          <input
            type="search"
            className="input input--sm tf-kanban-mobile-bar__search"
            aria-label="모바일 업무 검색"
            placeholder="업무 검색…"
            value={searchTerm}
            onChange={(e) => setSearchTerm(e.target.value)}
          />
          <button
            type="button"
            className={`btn btn--sm ${mobileFiltersOpen || activeFilterCount > 0 ? 'btn--primary' : 'btn--secondary'}`}
            aria-expanded={mobileFiltersOpen}
            onClick={() => setMobileFiltersOpen((prev) => !prev)}
          >
            {activeFilterCount > 0 ? `필터 (${activeFilterCount})` : '필터'}
          </button>
        </div>
      )}
      {cannotLoad === null && board.isSuccess && tasks.length > 0 && (
        <div
          className={`kboard-filters kboard-filters--kanban${mobileFiltersOpen ? ' is-mobile-open' : ''}`}
          role="group"
          aria-label="빠른 업무 필터"
        >
          {[
            { id: 'all' as const, label: `전체 (${countText(known ? assigneeFiltered.length : null)})` },
            {
              id: 'mine' as const,
              label: `내 업무만 (${countText(known && me != null ? assigneeFiltered.filter((t) => t.assignee_ids.includes(me.user_id)).length : null)})`,
            },
            { id: 'meeting' as const, label: `회의 출처 (${countText(known ? quickSummary.fromMeetings : null)})` },
            {
              id: 'manual' as const,
              label: `${MANUAL_TASK_BADGE} (${countText(known ? assigneeFiltered.length - quickSummary.fromMeetings : null)})`,
            },
            { id: 'overdue' as const, label: `지연됨 (${countText(known ? quickSummary.overdue : null)})` },
            {
              id: 'unassigned' as const,
              label: `미배정 (${countText(known ? assigneeFiltered.filter((t) => t.assignee_ids.length === 0).length : null)})`,
            },
          ].map((chip) => (
            <button
              key={chip.id}
              type="button"
              className={`kboard-filter-chip${quickFilter === chip.id ? ' is-active' : ''}`}
              aria-pressed={quickFilter === chip.id}
              onClick={() => setQuickFilter(chip.id)}
            >
              {chip.label}
            </button>
          ))}
          <input
            type="search"
            className="input input--sm"
            style={{ width: '160px', marginLeft: 'auto' }}
            aria-label="업무 제목·번호 필터"
            placeholder="제목·번호 검색"
            value={searchTerm}
            onChange={(e) => setSearchTerm(e.target.value)}
          />
          <div style={{ minWidth: '112px' }}>
            <DiscordSelect
              compact
              ariaLabel="우선순위 필터"
              value={priorityFilter}
              onChange={setPriorityFilter}
              options={[
                { value: '', label: '모든 우선순위' },
                ...PRIORITIES.map((p) => ({
                  value: String(p),
                  label: describePriority(p),
                })),
              ]}
            />
          </div>
          {hasActiveFilter && (
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => {
                setQuickFilter('all');
                setSelectedAssignee(null);
                setPriorityFilter('');
                setSearchTerm('');
              }}
            >
              필터 초기화
            </button>
          )}
        </div>
      )}
      {cannotLoad === null && tasks.length > 0 && (
        <div className="mobile-col-pills" role="tablist" aria-label="칸반 열 선택">
          {columns.map((c) => (
            <button
              key={c.status}
              type="button"
              role="tab"
              aria-selected={activeMobileCol === c.status}
              className={`mobile-col-pill ${activeMobileCol === c.status ? 'mobile-col-pill--active' : ''}`}
              onClick={() => {
                setActiveMobileCol(c.status);
                const el = document.getElementById(`col-${c.status}`);
                el?.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
              }}
            >
              <span className="col__dot" data-status={c.status} aria-hidden="true" />
              <span>{c.label}</span>
              <span className="mobile-col-pill__count">{c.tasks.length}</span>
            </button>
          ))}
        </div>
      )}
      <div className="board">
        {/* ⚠️ **못 받았는데 빈 칸반을 그리고 있었습니다** (결함 224). 새로
            가입한 사람이 남의 프로젝트 주소를 열면 서버는 403 을 주는데,
            화면은 아무 말 없이 텅 빈 판을 보여 줬습니다 — 「업무가 없는
            팀」 과 구별이 안 됩니다. 설정·기여도는 결함 211 에서 이미
            고쳤고, 여기가 빠져 있었습니다. */}
        {cannotLoad !== null && (
          <div className="empty" style={{ alignSelf: 'flex-start', flex: 1 }}>
            {cannotLoad}
          </div>
        )}
        {cannotLoad === null && board.isPending && (
          <div className="empty" role="status" style={{ alignSelf: 'flex-start', flex: 1 }}>
            업무 보드를 불러오는 중입니다…
          </div>
        )}
        {cannotLoad === null && board.isSuccess && tasks.length === 0 && (
          <div className="empty" style={{ alignSelf: 'flex-start', flex: 1 }}>
            <p style={{ margin: '0 0 var(--sp-3)' }}>{emptyBoardLine()}</p>
            <button
              type="button"
              className="btn btn--primary btn--sm"
              onClick={() => openCreateModal('todo')}
            >
              + 새 업무 만들기
            </button>
          </div>
        )}
        {cannotLoad === null &&
          tasks.length > 0 &&
          filteredTasks.length === 0 && (
            <div className="empty" style={{ alignSelf: 'flex-start', flex: 1 }}>
              선택한 조건에 해당하는 업무가 없습니다.{' '}
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                onClick={() => {
                  setQuickFilter('all');
                  setSelectedAssignee(null);
                  setPriorityFilter('');
                  setSearchTerm('');
                }}
              >
                필터 초기화
              </button>
            </div>
          )}
        {cannotLoad === null &&
          tasks.length > 0 &&
          filteredTasks.length > 0 &&
          columns.map((column) => (
            <section
              key={column.status}
              id={`col-${column.status}`}
              className={`col${overCol === column.status ? ' col--over' : ''}${activeMobileCol === column.status ? ' col--mobile-active' : ''}`}
              aria-label={`${column.label} ${column.tasks.length}건`}
              onDragOver={(e) => {
                if (e.dataTransfer.types.includes(TASK_DRAG_TYPE)) {
                  e.preventDefault();
                  setOverCol(column.status);
                }
              }}
              onDragLeave={() => setOverCol(null)}
              onDrop={(e) => {
                setOverCol(null);
                const id = draggedTaskId(e.dataTransfer.getData(TASK_DRAG_TYPE));
                const task = tasks.find((t) => t.id === id);
                if (task && canDropOn(task, column.status, statuses)) {
                  move(task, column.status);
                }
              }}
            >
              <div className="col__head">
                <span className="col__head-left">
                  <span className="col__dot" data-status={column.status} aria-hidden="true" />
                  <span>{column.label}</span>
                  <span className="col__count">{column.tasks.length}</span>
                </span>
                <button
                  type="button"
                  className="col__add-btn"
                  onClick={() => openCreateModal(column.status)}
                  title={`${column.label}에 새 업무 추가`}
                  aria-label={`${column.label}에 새 업무 추가`}
                >
                  +
                </button>
              </div>
              <div className="col__body">
                {column.tasks.length === 0 ? (
                  <div className="col__empty-drop">
                    카드를 끌어다 놓으세요
                  </div>
                ) : (
                  column.tasks.map((task) => (
                    <Card
                      key={task.id}
                      task={task}
                      allTasks={tasks}
                      statuses={statuses}
                      people={people}
                      assignablePeople={currentPeople}
                      onMove={move}
                      onToggleAssignee={toggleAssignee}
                      onPriority={setPriority}
                      onEdit={startEdit}
                      onDelete={remove}
                      onPreviewEvidence={setPreviewEvidenceTask}
                      focused={task.id === focusedTaskId}
                    />
                  ))
                )}
              </div>
            </section>
          ))}
      </div>
      {/* ⛔ **여기만 문구를 따로 짓고 있었습니다** (결함 283).
          무슨 일이 있었든 「바꾸지 못했습니다 — 새로고침한 뒤 다시 해
          보세요」 한 줄이었습니다. `load.ts` 가 그 문구 바로 옆에
          적어 둔 경고가 이것입니다 —

            "다시 시도하세요" 를 아무 데나 붙이지 않습니다. 다시 눌러도
            안 되는 실패(권한·충돌·잘못된 요청)에 그렇게 쓰면, 사람은
            되지 않는 것을 반복하다 제품을 불신하게 됩니다.

          재현했습니다: A 가 카드를 지운 뒤 B 가 그 카드를 옮기면 서버가
          **404** 를 주는데, 화면은 「새로고침한 뒤 다시 해 보세요」라고만
          했습니다. 누가 지웠다는 말은 어디에도 없습니다. 공용 어휘는
          그 자리에서 「대상이 없습니다 — 정하는 사이에 지워졌을 수
          있습니다」라고 말합니다. 화면 넷 중 셋은 진작 그 어휘를 쓰고
          있었고 칸반만 빠져 있었습니다 (실패 ②). */}
      {failed !== null && editingTask === null && !showCreateModal && (
        <div style={{ padding: '0 var(--sp-6) var(--sp-4)' }}>
          <Problem>{describeActionFailure(failed.what, failed.status, failed.detail)}</Problem>
        </div>
      )}

      <Dialog.Root
        open={showCreateModal}
        onOpenChange={(open) => {
          setShowCreateModal(open);
          if (!open) {
            setNewTitle('');
            setNewStatus('todo');
            setNewPriority(PRIORITY_DEFAULT);
            setNewStartDate('');
            setNewDeadline('');
            setNewAssignees([]);
            setNewBlockedBy([]);
            setCreateTitleError(null);
            createTask.reset();
          }
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="dialog-backdrop" />
          <Dialog.Content className="dialog" aria-label="새 업무 추가">
            <Dialog.Title className="sec__title" style={{ margin: '0 0 16px', fontSize: '16px', fontWeight: 600 }}>
              새 업무 추가
            </Dialog.Title>
            <Dialog.Description className="visually-hidden">
              새 칸반 업무의 제목, 상태, 우선순위, 담당자 및 일정을 입력합니다.
            </Dialog.Description>
            <form noValidate onSubmit={handleCreateTask} style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                <span>제목 (필수)</span>
                <input
                  ref={createTitleRef}
                  type="text"
                  required
                  className="input"
                  style={{
                    padding: '6px 8px',
                    border: '1px solid var(--c-line)',
                    borderRadius: 'var(--r-sm)',
                    background: 'var(--c-surface)',
                    color: 'var(--c-ink)',
                  }}
                  value={newTitle}
                  onChange={(e) => {
                    setNewTitle(e.target.value);
                    if (createTitleError !== null) setCreateTitleError(null);
                  }}
                  placeholder="할 일을 입력하세요"
                />
              </label>
              <Problem id="create-title-problem" tone="incomplete">{createTitleError}</Problem>
              <div style={{ display: 'flex', gap: '8px' }}>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1 }}>
                  <span>생성 열 (상태)</span>
                  <DiscordSelect
                    compact
                    ariaLabel="생성 열 상태"
                    value={newStatus}
                    onChange={setNewStatus}
                    options={(statuses.length > 0 ? statuses : ['todo', 'in_progress', 'review', 'done']).map(
                      (st) => ({ value: st, label: describeStatus(st) }),
                    )}
                  />
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1 }}>
                  <span>우선순위</span>
                  <DiscordSelect
                    compact
                    ariaLabel="우선순위"
                    value={String(newPriority)}
                    onChange={(val) => setNewPriority(Number(val))}
                    options={PRIORITIES.map((p) => ({
                      value: String(p),
                      label: describePriority(p),
                    }))}
                  />
                </div>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                <span>담당자 (복수 선택 가능)</span>
                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: '8px',
                    padding: '6px 8px',
                    border: '1px solid var(--c-line)',
                    borderRadius: 'var(--r-sm)',
                    background: 'var(--c-surface)',
                  }}
                >
                  {currentPeople.map((p) => {
                    const checked = newAssignees.includes(p.user_id);
                    return (
                      <label
                        key={p.user_id}
                        style={{ display: 'inline-flex', alignItems: 'center', gap: '4px', cursor: 'pointer' }}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => setNewAssignees((prev) => toggled(prev, p.user_id))}
                        />
                        <span>{labelInList(p, currentPeople)}</span>
                      </label>
                    );
                  })}
                </div>
              </div>
              <p className="t12 muted" style={{ margin: 0 }}>
                {unknownOriginNote()}
              </p>
              {tasks.length > 0 && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                  <span>선행 업무 (선택)</span>
                  <div
                    style={{
                      display: 'flex',
                      flexDirection: 'column',
                      gap: '4px',
                      maxHeight: '100px',
                      overflowY: 'auto',
                      padding: '6px 8px',
                      border: '1px solid var(--c-line)',
                      borderRadius: 'var(--r-sm)',
                      background: 'var(--c-surface)',
                    }}
                  >
                    {tasks.map((t) => (
                      <label
                        key={t.id}
                        style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}
                      >
                        <input
                          type="checkbox"
                          checked={newBlockedBy.includes(t.id)}
                          onChange={() => setNewBlockedBy((prev) => toggled(prev, t.id))}
                        />
                        <span>
                          <span className="num">{t.marker}</span> {t.title}
                        </span>
                      </label>
                    ))}
                  </div>
                </div>
              )}
              <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1, minWidth: '140px' }}>
                  <span>시작일</span>
                  <DatePicker
                    id="create-start-date"
                    ariaLabel="업무 시작일"
                    value={newStartDate || null}
                    onChange={(v) => setNewStartDate(v ?? '')}
                  />
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1, minWidth: '140px' }}>
                  <span>마감일</span>
                  <DatePicker
                    id="create-deadline"
                    ariaLabel="업무 마감일"
                    value={newDeadline || null}
                    onChange={(v) => setNewDeadline(v ?? '')}
                  />
                </div>
              </div>
              <Problem id="create-date-problem" tone="incomplete">{createDateProblem}</Problem>
              {createTask.error != null && (
                <Problem>
                  {describeActionFailure('새 업무 만들기', statusOf(createTask.error), detailOf(createTask.error))}
                </Problem>
              )}
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '8px' }}>
                <Dialog.Close asChild>
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                  >
                    취소
                  </button>
                </Dialog.Close>
                <button
                  type="submit"
                  className={`btn btn--primary btn--sm${createDateProblem !== null ? ' btn--unmet' : ''}`}
                  aria-disabled={createTask.isPending || createDateProblem !== null}
                  aria-describedby={createDateProblem !== null ? 'create-date-problem' : undefined}
                  onClick={(e) => {
                    if (createTask.isPending) {
                      e.preventDefault();
                      return;
                    }
                    if (createDateProblem !== null) {
                      e.preventDefault();
                      document.getElementById('create-deadline')?.focus();
                    }
                  }}
                >
                  {createTask.isPending ? '생성 중…' : '만들기'}
                </button>
              </div>
            </form>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      {/* 회의 근거 인라인 미리보기 모달 */}
      <Dialog.Root open={previewEvidenceTask !== null} onOpenChange={(open) => { if (!open) setPreviewEvidenceTask(null); }}>
        <Dialog.Portal>
          <Dialog.Overlay className="dialog-backdrop" />
          <Dialog.Content className="dialog" aria-label="회의 근거 미리보기">
            <Dialog.Title className="sec__title" style={{ margin: '0 0 14px', fontSize: '16px', fontWeight: 600 }}>
              <span aria-hidden="true">📌</span> 회의 근거 및 맥락 미리보기
            </Dialog.Title>
            <Dialog.Description className="visually-hidden">
              이 업무의 출처 회의와 근거 발언 원문을 확인합니다.
            </Dialog.Description>
            {previewEvidenceTask && previewEvidenceTask.origin && (() => {
              const targetIds = new Set(previewEvidenceTask.origin.evidence_utterance_ids);
              const evidenceRows = previewTimeline.data
                ? timelineRows(previewTimeline.data.utterances, []).filter(
                    (r): r is Extract<ReturnType<typeof timelineRows>[number], { kind: 'utterance' }> =>
                      r.kind === 'utterance' && targetIds.has(r.view.id),
                  )
                : [];
              return (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
                <div style={{ background: 'var(--c-sunken)', padding: '12px', borderRadius: 'var(--r-md)', border: '1px solid var(--c-line)' }}>
                  <span className="t12 faint">업무명 ({previewEvidenceTask.marker.replace(/^TASK-/, '#')})</span>
                  <p style={{ margin: '4px 0 0 0', fontWeight: 600, fontSize: '14px' }}>
                    {previewEvidenceTask.title}
                  </p>
                </div>

                <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span className="t12 faint">출처 회의</span>
                    <span className="dc-badge dc-badge--ok">승인된 정식 업무</span>
                  </div>
                  <strong style={{ fontSize: '14px' }}>
                    {meetingLabel(previewEvidenceTask.origin.meeting_title, previewEvidenceTask.origin.meeting_id)}
                  </strong>
                  <span className="t12 muted">
                    근거 발언 {previewEvidenceTask.origin.evidence_utterance_ids.length}건
                    {' · '}
                    {previewEvidenceTask.origin.evidence_utterance_ids.map((id) => `#${id}`).join(', ')}
                  </span>
                </div>

                <div style={{ background: 'var(--c-surface)', padding: '12px', borderRadius: 'var(--r-md)', border: '1px solid var(--c-line)', display: 'flex', flexDirection: 'column', gap: '8px', maxHeight: '220px', overflowY: 'auto' }}>
                  <span className="t12" style={{ color: 'var(--c-evidence)', fontWeight: 600 }}>
                    근거 발언 원문
                  </span>
                  {previewTimeline.isPending && (
                    <p className="t12 muted" style={{ margin: 0 }}>발언 내용을 불러오는 중입니다…</p>
                  )}
                  {previewTimeline.isError && (
                    <Problem>
                      {describeLoadFailure(
                        '발언 원문',
                        previewTimeline.error instanceof ApiError ? previewTimeline.error.status : null,
                      )}
                    </Problem>
                  )}
                  {previewTimeline.isSuccess && evidenceRows.length === 0 && (
                    <p className="t12 muted" style={{ margin: 0 }}>
                      연결된 발언 원문을 찾지 못했습니다 — 아래 링크에서 전체 회의록을 확인하세요.
                    </p>
                  )}
                  {evidenceRows.map((row) => (
                    <div key={row.view.id} className="tf-preview-utterance">
                      <div className="tf-preview-utterance__head">
                        <span className="num">{row.view.at}</span>
                        <strong>{row.view.speaker ?? '미확인 발언자'}</strong>
                        <span className="t12 faint num">#{row.view.id}</span>
                      </div>
                      <p className="t13" style={{ margin: '4px 0 0 0', lineHeight: 1.5 }}>{row.view.text}</p>
                    </div>
                  ))}
                </div>

                <div style={{ display: 'flex', gap: '8px', justifyContent: 'flex-end', marginTop: '8px' }}>
                  <Link
                    to={`/meeting/${previewEvidenceTask.origin.meeting_id}/review`}
                    className="btn btn--secondary btn--sm"
                    onClick={() => setPreviewEvidenceTask(null)}
                  >
                    전체 회의록 & 음성 재생 보기 →
                  </Link>
                  <Dialog.Close asChild>
                    <button type="button" className="btn btn--primary btn--sm">
                      닫기
                    </button>
                  </Dialog.Close>
                </div>
              </div>
              );
            })()}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <Dialog.Root
        open={editingTask !== null}
        onOpenChange={(open) => {
          if (!open) {
            setEditingTask(null);
            setEditTitleError(null);
            patchTask.reset();
            setAssignees.reset();
          }
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="dialog-backdrop" />
          <Dialog.Content className="dialog" aria-label="업무 수정">
            <Dialog.Title className="sec__title" style={{ margin: '0 0 16px', fontSize: '16px', fontWeight: 600 }}>
              업무 수정
            </Dialog.Title>
            <Dialog.Description className="visually-hidden">
              선택한 업무의 제목, 상태, 우선순위, 담당자, 일정 및 선행 업무를 수정합니다.
            </Dialog.Description>
            <form noValidate onSubmit={handleSaveEdit} style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                <span>제목</span>
                <input
                  ref={editTitleRef}
                  type="text"
                  required
                  className="input"
                  style={{
                    padding: '6px 8px',
                    border: '1px solid var(--c-line)',
                    borderRadius: 'var(--r-sm)',
                    background: 'var(--c-surface)',
                    color: 'var(--c-ink)',
                  }}
                  value={editTitle}
                  onChange={(e) => {
                    setEditTitle(e.target.value);
                    if (editTitleError !== null) setEditTitleError(null);
                  }}
                />
              </label>
              <Problem id="edit-title-problem" tone="incomplete">{editTitleError}</Problem>
              <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1, minWidth: '130px' }}>
                  <span>상태</span>
                  <DiscordSelect
                    compact
                    ariaLabel="업무 상태"
                    value={editStatus}
                    onChange={setEditStatus}
                    options={(statuses.length > 0 ? statuses : ['todo', 'in_progress', 'review', 'done']).map(
                      (st) => ({ value: st, label: describeStatus(st) }),
                    )}
                  />
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1, minWidth: '130px' }}>
                  <span>우선순위</span>
                  <DiscordSelect
                    compact
                    ariaLabel="업무 우선순위"
                    value={String(editPriority)}
                    onChange={(val) => setEditPriority(Number(val))}
                    options={PRIORITIES.map((p) => ({
                      value: String(p),
                      label: describePriority(p),
                    }))}
                  />
                </div>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                <span>담당자</span>
                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: '8px',
                    padding: '6px 8px',
                    border: '1px solid var(--c-line)',
                    borderRadius: 'var(--r-sm)',
                    background: 'var(--c-surface)',
                  }}
                >
                  {[
                    ...currentPeople.map((p) => ({ ...p, former: false })),
                    ...formerPeople
                      .filter(
                        (f) =>
                          (editingTask?.assignee_ids.includes(f.user_id) ||
                            editAssignees.includes(f.user_id)) &&
                          !currentPeople.some((c) => c.user_id === f.user_id),
                      )
                      .map((f) => ({ ...f, former: true })),
                  ].map((p) => (
                    <label
                      key={p.user_id}
                      style={{ display: 'inline-flex', alignItems: 'center', gap: '4px', cursor: 'pointer' }}
                    >
                      <input
                        type="checkbox"
                        checked={editAssignees.includes(p.user_id)}
                        onChange={() => setEditAssignees((prev) => toggled(prev, p.user_id))}
                      />
                      <span>
                        {labelInList(p, people)}
                        {p.former ? ' (나감)' : ''}
                      </span>
                    </label>
                  ))}
                </div>
              </div>
              <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1, minWidth: '140px' }}>
                  <span>시작일</span>
                  <DatePicker
                    id="edit-start-date"
                    ariaLabel="업무 시작일"
                    value={editStartDate || null}
                    onChange={(v) => setEditStartDate(v ?? '')}
                  />
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px', flex: 1, minWidth: '140px' }}>
                  <span>마감일</span>
                  <DatePicker
                    id="edit-deadline"
                    ariaLabel="업무 마감일"
                    value={editDeadline || null}
                    onChange={(v) => setEditDeadline(v ?? '')}
                  />
                </div>
              </div>
              {editingTask !== null && (editDeadline || null) !== (editingTask.deadline ?? null) && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                  <span>마감일 변경 사유 (선택 — 활동 기록에 남김)</span>
                  <input
                    type="text"
                    className="input"
                    value={editDeadlineReason}
                    onChange={(e) => setEditDeadlineReason(e.target.value)}
                    placeholder="예: API 범위 변경으로 일정 조정"
                  />
                </label>
              )}
              <Problem id="edit-date-problem" tone="incomplete">{editDateProblem}</Problem>
              {(patchTask.error != null || setAssignees.error != null) && (
                <Problem>
                  {patchTask.error != null
                    ? describeActionFailure('업무 바꾸기', statusOf(patchTask.error), detailOf(patchTask.error))
                    : describeActionFailure('담당자 바꾸기', statusOf(setAssignees.error), detailOf(setAssignees.error))}
                </Problem>
              )}
              {tasks.filter((t) => t.id !== editingTask?.id).length > 0 && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: '13px' }}>
                  <span>선행 업무 (이 업무보다 먼저 끝나야 하는 일)</span>
                  <div
                    style={{
                      display: 'flex',
                      flexDirection: 'column',
                      gap: '4px',
                      maxHeight: '120px',
                      overflowY: 'auto',
                      padding: '6px 8px',
                      border: '1px solid var(--c-line)',
                      borderRadius: 'var(--r-sm)',
                      background: 'var(--c-surface)',
                    }}
                  >
                    {tasks
                      .filter((t) => t.id !== editingTask?.id)
                      .map((t) => {
                        const checked = editBlockedBy.includes(t.id);
                        return (
                          <label
                            key={t.id}
                            style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() => setEditBlockedBy((prev) => toggled(prev, t.id))}
                            />
                            <span>
                              <span className="num">{t.marker}</span> {t.title} · <span className="t12 muted">{describeStatus(t.status)}</span>
                            </span>
                          </label>
                        );
                      })}
                  </div>
                </div>
              )}
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '8px' }}>
                <Dialog.Close asChild>
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                  >
                    취소
                  </button>
                </Dialog.Close>
                <button
                  type="submit"
                  className={`btn btn--primary btn--sm${editDateProblem !== null ? ' btn--unmet' : ''}`}
                  aria-disabled={patchTask.isPending || setAssignees.isPending || editDateProblem !== null}
                  aria-describedby={editDateProblem !== null ? 'edit-date-problem' : undefined}
                  onClick={(e) => {
                    if (patchTask.isPending || setAssignees.isPending) {
                      e.preventDefault();
                      return;
                    }
                    if (editDateProblem !== null) {
                      e.preventDefault();
                      document.getElementById('edit-deadline')?.focus();
                    }
                  }}
                >
                  {patchTask.isPending || setAssignees.isPending ? '저장 중…' : '저장'}
                </button>
              </div>
            </form>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </AppShell>
  );
}
