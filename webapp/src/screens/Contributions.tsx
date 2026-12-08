import { useEffect, useMemo, useState } from 'react';
import { labelInList } from '@lib/people/labels.ts';
import { teamDateTime } from '@lib/time/calendar.ts';
import { Link, useParams } from 'react-router-dom';
import { appSecondaryHref } from '@lib/nav/links.ts';
import { AppShell } from '../components/AppShell.tsx';
import { TrackRibbon } from '../components/TrackRibbon.tsx';
import { Chain, type ChainLink } from '../components/Chain.tsx';
import { Stat } from '../components/Stat.tsx';
import { Why } from '../components/Why.tsx';
import { useConfirmFinals, useContributions, useFinals, useMe, useMeetings, useMembers, useTasks } from '../api/hooks.ts';
import { describeStatus, type Task } from '@lib/kanban/board.ts';
import { meetingLabel } from '@lib/ui/naming.ts';
import { ApiError } from '../api/client.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';
import {
  confidenceRibbon,
  describeTeamRibbon,
  ribbonReading,
  sharedConfidence,
} from '@lib/contribution/ribbon.ts';
import {
  categoriesForDisplay,
  describeCategory,
  describeRange,
  nothingMeasured,
  hasNoEvidence,
  integrityNotes,
  nameOf,
  orderForDisplay,
  readBeforeTheNumber,
  roleOf,
  teamConfidenceLine,
  teamWarnings,
  uncertaintySpans,
  describeWidth,
  describeWidthNote,
  type MemberScore,
  type Person,
} from '@lib/contribution/view.ts';
import {
  adjustmentsToRestore,
  BLIND_CONFIRM,
  confirmBlockOf,
  whyCannotConfirm,
  firstGapOf,
  describeFinals,
  needsReasonFor,
  problemsWith,
  systemLabel,
  toPayload,
  type ConfirmBlock,
  type Draft,
} from '@lib/contribution/final.ts';
import { Problem } from '../components/Problem.tsx';
import { confirmAction } from '../components/ConfirmDialog.tsx';

function csvCell(value: string | number): string {
  const raw = String(value);
  const safe = /^[=+\-@\t\r]/.test(raw) ? `'${raw}` : raw;
  return `"${safe.replace(/"/g, '""')}"`;
}

// 기여도 — 세 사람과 확정 폼이 **한 화면에 동시에** 보인다 (지시서 09).
//
// 불변식: 이름순 고정 · 구간(단일 점수 없음) · 결측은 황토 · 확정은 사람이.
// 리본 채움은 **확신도** 비례입니다 — 기여도에 비례하면 그게 순위표입니다.

/**
 * 이 사람의 근거를 **사슬**로 — 회의 → 업무 → 일정 준수.
 */
function evidenceChain(
  member: MemberScore,
  projectId: number,
  latestReviewMeetingId: number | null,
): ChainLink[] {
  const gaps = new Set((member.measurement_gaps ?? []).map((g) => g.category));
  const counts = new Map(categoriesForDisplay(member).map((c) => [c.category, c.event_count]));
  return ['meeting', 'task', 'schedule'].map((category) => {
    const label = describeCategory(category);
    if (nothingMeasured(member)) {
      return { label, value: null, hint: `아직 ${label} 기록을 잰 적이 없습니다 — 0이 아니라 모르는 값입니다` };
    }
    if (gaps.has(category)) {
      return { label, value: null, hint: `${label} 기여를 측정하지 못했습니다 — 0이 아니라 모르는 값입니다` };
    }
    const n = counts.get(category) ?? 0;
    const to =
      category === 'meeting'
        ? latestReviewMeetingId !== null
          ? `/meeting/${latestReviewMeetingId}/review`
          : `/?project=${projectId}`
        : `/project/${projectId}/kanban?assignee=${member.user_id}`;
    return {
      label,
      value: String(n),
      to: n > 0 ? to : undefined,
      hint:
        n === 0
          ? `${label} 활동 기록이 0건입니다 — 측정은 됐고, 값이 0입니다`
          : category === 'meeting'
            ? `회의 발언 근거 ${n}건 — 최근 처리된 회의 원문·녹음에서 확인`
            : `${label} 근거 ${n}건 — 이 팀원의 칸반 업무 보기`,
    };
  });
}

/* ⛔ 여기서 `new Date(iso).getHours()` 로 그리고 있었습니다 — **브라우저
   달력**입니다. 이 제품의 마감일·달력은 팀 달력(`Asia/Seoul`)이라, 한
   화면에서 달력 두 벌이 섞였습니다(결함 246). 판단은 `@lib`. */
function fmtComputedAt(iso: string): string {
  return teamDateTime(iso) ?? '—';
}

export default function Contributions() {
  const params = useParams();
  const projectId = Number(params['projectId']);
  const validProjectId = Number.isInteger(projectId) && projectId > 0;
  const score = useContributions(validProjectId ? projectId : undefined);
  const finals = useFinals(validProjectId ? projectId : undefined);
  const membersQuery = useMembers(validProjectId ? projectId : undefined);
  const board = useTasks(validProjectId ? projectId : undefined);
  const meetingsQuery = useMeetings(validProjectId ? projectId : undefined);
  const { data: me } = useMe();
  const [expandedTraceUid, setExpandedTraceUid] = useState<number | null>(null);

  const people: Person[] = useMemo(
    () =>
      (membersQuery.data ?? []).map((m) => ({
        user_id: m.user_id,
        name: m.name,
        role_shares: m.role_shares,
        project_role: m.project_role,
      })),
    [membersQuery.data],
  );

  /* 확정은 **관리자·소유자만**입니다 (결함 392). ⚠️ `?? null` 이 아니라
     `undefined` 를 살립니다 — 명단이 오기 전에 「권한이 없다」고 단언하지
     않기 위해서입니다(결함 254). 문장은 `@lib` 이 고릅니다. */
  const myRole = membersQuery.isSuccess
    ? (membersQuery.data?.find((m) => m.user_id === me?.user_id)?.project_role ?? null)
    : undefined;

  // 입력 상태 — 칸을 안 건드리면 null(시스템 값 그대로).
  const [values, setValues] = useState<Record<number, string>>({});
  const [reasons, setReasons] = useState<Record<number, string>>({});
  const [restored, setRestored] = useState(false);
  const [dirty, setDirty] = useState(false);
  const confirm = useConfirmFinals(projectId);

  /* ⚠️ **나간 사람은 `people` 에 없습니다** (결함 222). 그 사람의 기록은
     계산에 그대로 들어가므로 줄은 그려지는데, 이름을 못 찾아 「사용자 #3」
     이 뜹니다. 서버가 이름을 같이 보내 주므로 합쳐서 씁니다. */
  const formerPeople = useMemo(() => score.data?.former_members ?? [], [score.data]);
  const everyone = useMemo(() => [...people, ...formerPeople], [people, formerPeople]);
  const peopleLabels = useMemo(
    // 결함 345 — 이름표는 `@lib` 한 곳에서.
    () => new Map(everyone.map((p) => [p.user_id, labelInList(p, everyone)])),
    [everyone],
  );

  // FE-007: 퇴역한 GitHub·코드 사유를 팀원 카드와 팀 경고 양쪽에서 일괄 제거한다.
  const cleanedTeam = useMemo(() => {
    if (!score.data) return undefined;
    return {
      ...score.data,
      skipped_categories: (score.data.skipped_categories ?? []).filter((c) => c !== 'code'),
    };
  }, [score.data]);

  const members = useMemo(
    () =>
      score.data
        ? orderForDisplay(score.data.members, everyone).map((mem) => ({
            ...mem,
            confidence_reasons: mem.confidence_reasons.filter(
              (r) => !r.includes('GitHub') && !r.includes('코드'),
            ),
          }))
        : [],
    [score.data, everyone],
  );
  const spans = useMemo(() => uncertaintySpans(members), [members]);

  // 프로젝트가 바뀌면 이전 프로젝트의 입력값·복원 상태를 초기화합니다.
  useEffect(() => {
    setValues({});
    setReasons({});
    setRestored(false);
    setDirty(false);
    setExpandedTraceUid(null);
  }, [projectId]);

  const allTasks = useMemo(() => board.data?.tasks ?? [], [board.data]);
  const processedMeetings = useMemo(
    () =>
      (meetingsQuery.data ?? []).filter(
        (mt) => mt.status === 'confirmed' || mt.status === 'needs_review',
      ),
    [meetingsQuery.data],
  );
  const latestReviewMeetingId = processedMeetings[0]?.meeting_id ?? null;

  const tasksByMember = useMemo(() => {
    const map = new Map<number, { done: Task[]; active: Task[] }>();
    for (const task of allTasks) {
      for (const uid of task.assignee_ids ?? []) {
        const entry = map.get(uid) ?? { done: [], active: [] };
        if (task.status === 'done') entry.done.push(task);
        else entry.active.push(task);
        map.set(uid, entry);
      }
    }
    return map;
  }, [allTasks]);

  // 초기 표본 쏠림 감지: 완료된 회의 출처 업무가 팀원 수보다 적고 진행·예정 업무가 남아 있는 초기 단계
  const earlySampleNote = useMemo(() => {
    if (members.length < 2) return null;
    const meetingTasks = allTasks.filter((t) => t.origin !== null);
    const doneCount = meetingTasks.filter((t) => t.status === 'done').length;
    const activeCount = meetingTasks.filter((t) => t.status !== 'done').length;
    if (doneCount > 0 && doneCount < members.length && activeCount > 0) {
      return `초기 표본 참고: 현재 완료된 회의 업무가 ${doneCount}건뿐이고 진행 중·예정 업무가 ${activeCount}건 남아 있습니다. 초기에는 먼저 완료한 팀원에게 업무·일정 비중이 크게 몰려 보이므로, 팀원당 최소 1건 이상 완료된 뒤 함께 비교하세요.`;
    }
    return null;
  }, [allTasks, members.length]);

  const systemValues = useMemo(
    () => new Map(members.map((m) => [m.user_id, m.share])),
    [members],
  );

  const unmeasured = useMemo(
    () => new Set(members.filter(nothingMeasured).map((m) => m.user_id)),
    [members],
  );

  // 남이 조정해 둔 값을 빈칸으로 그리면 다음 확정에서 조용히 지워집니다 (결함 97).
  // 이미 확정한 값이 있으면 시스템 값으로 확정한 칸도 그대로 복원해 새로고침 후
  // "3칸 남음"으로 보이지 않게 합니다.
  useEffect(() => {
    if (restored || dirty || !score.data || !finals.data || finals.data.finals.length === 0) return;
    const restore = adjustmentsToRestore(finals.data.finals, unmeasured);
    const v: Record<number, string> = {};
    const r: Record<number, string> = {};
    for (const f of finals.data.finals) {
      const item = restore.get(f.user_id);
      if (item !== undefined) {
        v[f.user_id] = String(item.final_value);
        r[f.user_id] = item.reason;
      } else {
        v[f.user_id] = Number.isInteger(f.final_value)
          ? String(f.final_value)
          : f.final_value.toFixed(1);
        if (f.reason?.trim()) r[f.user_id] = f.reason;
      }
    }
    setValues(v);
    setReasons(r);
    setRestored(true);
  }, [restored, dirty, score.data, finals.data, unmeasured]);

  const drafts: Draft[] = members.map((m) => {
    const raw = values[m.user_id] ?? '';
    return {
      user_id: m.user_id,
      final_value: raw.trim() === '' ? null : Number(raw),
      reason: reasons[m.user_id] ?? '',
    };
  });
  const problems = problemsWith(drafts, systemValues, unmeasured);
  const changed = drafts.filter(
    (d) =>
      d.final_value !== null &&
      !Number.isNaN(d.final_value) &&
      (unmeasured.has(d.user_id) || needsReasonFor(d, systemValues)),
  );

  // 확정값은 시스템이 아니라 **팀이 적습니다** (v2 F1-4). 빈 칸은 더 이상
  // "시스템 값 그대로"가 아니라 "아직 안 정함"이고, 다 정해야 확정이 열립니다.
  const allFilled =
    members.length > 0 &&
    drafts.every((d) => d.final_value !== null && !Number.isNaN(d.final_value));

  const effectiveSum = drafts.reduce(
    (sum, d) =>
      sum + (d.final_value !== null && !Number.isNaN(d.final_value) ? d.final_value : 0),
    0,
  );
  const sumOff = allFilled && Math.abs(effectiveSum - 100) > 0.05;
  const unfilled = drafts.filter((d) => d.final_value === null || Number.isNaN(d.final_value)).length;

  // 저장된 확정을 모르는 채로 확정하면 남의 조정을 지울 수 있습니다.
  const blind = finals.isError;

  // 확정이 막혀 있다면 **무엇 때문인지**. ⚠️ 판단은 `@lib` 한 벌이고
  // (`confirmBlockOf`), 여기서는 그 갈래를 **사유 문단의 id** 로 옮기기만
  // 합니다 — 레거시는 같은 갈래를 문장으로 옮깁니다(결함 372). 여기서
  // 다시 `if` 사슬을 쓰면 그 순간 두 벌입니다(대표 실패 ②).
  const confirmBlock = confirmBlockOf({
    myRole,
    memberCount: members.length,
    unfilled,
    problems,
    blind,
    sending: confirm.isPending,
  });

  /** 갈래 → 사유 문단의 id. `Record` 라 갈래가 늘면 **여기가 컴파일
   *  오류**가 되어, 새 갈래에 할 말을 정하기 전에는 못 지나갑니다.
   *  `null` 인 둘은 사유 문단이 아니라 버튼 상태로 알리는 것들입니다. */
  const CONFIRM_REASON_ID: Record<ConfirmBlock, string | null> = {
    'not-allowed': 'confirm-not-allowed',
    sending: null,
    'no-members': null,
    unfilled: 'confirm-unfilled',
    problems: 'confirm-problems',
    blind: 'confirm-blind',
  };
  const confirmBlocked = confirmBlock === null ? null : CONFIRM_REASON_ID[confirmBlock];

  /** 막힌 버튼을 눌렀을 때 **데려갈 자리**. 알려만 주고 갈 곳이 없으면
   *  이 저장소의 실패 ③(할 일을 알려 주고 그 일을 할 자리를 안 줌)입니다. */
  const focusFirstGap = () => {
    // ⚠️ **어느 칸인가**는 `@lib` 이 정합니다 — 레거시도 같은 답을 씁니다.
    // 여기서 다시 `find` 사슬을 쓰면 두 벌입니다(결함 372).
    const gap = firstGapOf(drafts, systemValues, (id) => reasons[id] ?? '');
    const target = gap === null ? null : `${gap.field === 'value' ? 'final' : 'reason'}-${gap.userId}`;
    if (target === null) return;
    const el = document.getElementById(target);
    if (el instanceof HTMLInputElement) {
      el.scrollIntoView({ block: 'center' });
      el.focus();
    }
  };

  if (!validProjectId) {
    return (
      <AppShell title="기여도">
        <div className="panes">
          <section className="pane">
            <div className="pane__body">
              <div className="empty">{describeLoadFailure('프로젝트', 404)}</div>
            </div>
          </section>
        </div>
      </AppShell>
    );
  }

  if (score.isPending || membersQuery.isPending) {
    return (
      <AppShell title="기여도">
        <div className="panes">
          <section className="pane">
            <div className="pane__body" aria-busy="true" />
          </section>
        </div>
      </AppShell>
    );
  }

  if (score.isError || !score.data) {
    return (
      <AppShell title="기여도">
        <div className="panes">
          <section className="pane">
            <div className="pane__body">
              {/* ⚠️ 예전에는 무슨 일이 있었든 **"네트워크를 확인한 뒤
                  새로고침하세요"** 였습니다. 없는 프로젝트를 열어도 그렇게
                  말했고, 네트워크는 멀쩡한데 사람은 와이파이를 껐다 켰습니다.
                  무엇이 일어났는지에 따라 **할 일이 다릅니다.** */}
              <div className="empty">
                {describeLoadFailure(
                  /* ⚠️ 404 일 때 없는 것은 **기여도가 아니라 프로젝트**
                     입니다 — `/api/projects/{id}/contributions` 가 404 를
                     주는 경우가 그것입니다. "이 기여도를 찾을 수
                     없습니다" 는 사람에게 무엇을 고치라는 말인지 안
                     알려 줍니다. */
                  '프로젝트',
                  score.error instanceof ApiError ? score.error.status : null,
                )}
              </div>
            </div>
          </section>
        </div>
      </AppShell>
    );
  }

  const team = cleanedTeam!;
  const memberOrder = new Map(members.map((m, idx) => [m.user_id, idx]));
  const orderedFinals = finals.data
    ? [...finals.data.finals].sort(
        (a, b) => (memberOrder.get(a.user_id) ?? Number.MAX_SAFE_INTEGER) - (memberOrder.get(b.user_id) ?? Number.MAX_SAFE_INTEGER),
      )
    : [];
  // ⚠️ **나간 사람 이름도 찾을 수 있어야** 합니다 — 「측정 불가」 줄이
  //    그 사람을 부를 수 있습니다 (결함 222).
  const warnings = teamWarnings(team, everyone);
  // 맨 앞에 세울 한 줄 — 「서로 비교하지 마세요」가 이 화면에서 가장 중요한
  // 문장입니다. 없으면(팀 신뢰도가 낮지 않으면) 첫 경고를 세웁니다.
  const headline = warnings.find((w) => w.includes('비교하지 마세요')) ?? warnings[0];
  const teamConfidence = sharedConfidence(members.map((m) => m.confidence));

  return (
    <AppShell
      title="기여도"
      meta={
        <span className="meta-chips">
          <span className="meta-chip">
            업데이트 <strong>{fmtComputedAt(team.computed_at)}</strong>
          </span>
        </span>
      }
      actions={
        <div className="tf-row-actions">
          <Link
            to={appSecondaryHref('reports', projectId)}
            className="btn btn--primary btn--sm"
          >
            제출용 보고서 →
          </Link>
          <button
            type="button"
            className="btn btn--secondary btn--sm"
            aria-label="기여도 요약 CSV 다운로드"
            onClick={() => {
              const catCell = (m: MemberScore, cat: string): string | number => {
                if (nothingMeasured(m)) return '측정 불가';
                if ((m.measurement_gaps ?? []).some((g) => g.category === cat)) return '측정 불가';
                return categoriesForDisplay(m).find((c) => c.category === cat)?.event_count ?? 0;
              };
              const rows = [
                ['이름', '역할', '기여도 구간', '신뢰도', '총 근거 건수', '회의', '업무', '일정 준수']
                  .map(csvCell)
                  .join(','),
                ...members.map((m) => {
                  const name = nameOf(m.user_id, people, formerPeople);
                  const role = roleOf(m, people);
                  const range = describeRange(m);
                  const conf = teamConfidenceLine(m.confidence_label);
                  const meetingEv = catCell(m, 'meeting');
                  const taskEv = catCell(m, 'task');
                  const schedEv = catCell(m, 'schedule');
                  const totalEv = nothingMeasured(m)
                    ? '측정 불가'
                    : categoriesForDisplay(m)
                        .filter((c) => c.category !== 'code')
                        .reduce((acc, c) => acc + (c.event_count ?? 0), 0);
                  return [name, role, range, conf, totalEv, meetingEv, taskEv, schedEv]
                    .map(csvCell)
                    .join(',');
                }),
              ];
              const csv = '\uFEFF' + rows.join('\r\n');
              const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
              const url = URL.createObjectURL(blob);
              const a = document.createElement('a');
              a.href = url;
              a.download = `project-${projectId ?? 'team'}-contributions.csv`;
              a.click();
              window.setTimeout(() => URL.revokeObjectURL(url), 1000);
            }}
          >
            CSV 내보내기
          </button>
        </div>
      }
    >
      <div className="panes">
        <section className="pane tf-contrib-pane">
          {warnings.length > 0 && (
            /* ⭐ **경고문은 지우지 않습니다** (검수 D). 다만 셋을 한꺼번에
               펼쳐 두면 110px 짜리 글자 벽이 되고, 늘 있는 글자는 배경이
               되어 정작 아무도 안 읽습니다.
               그래서 **가장 중요한 한 줄만** 세워 두고 — 서로를 비교하지
               말라는 그 문장입니다 — 나머지는 `?` 한 번에 원문 그대로. */
            <div className="warnband" role="note">
              <p>
                <strong>⚠</strong> {headline}
              </p>
              <Why about="이 수치를 읽기 전에" lines={warnings} />
            </div>
          )}

          {earlySampleNote && (
            <div className="warnband warnband--early" role="note">
              <p>
                <strong>ℹ</strong> {earlySampleNote}
              </p>
            </div>
          )}

          {/* ⭐ 확신도는 **팀 값 하나**입니다 — 사람 줄마다 그리면 팀에 대해
              아는 것을 사람에 대해 아는 것처럼 말하게 됩니다 (결함 248).
              값이 갈라지는 날이 오면 `sharedConfidence` 가 `null` 을 주고
              이 줄은 안 그려집니다. */}
          {teamConfidence !== null && (
            <div className="teamconf">
              <span className="teamconf__who">팀 전체</span>
              <TrackRibbon
                size="md"
                segments={confidenceRibbon(teamConfidence)}
                label={describeTeamRibbon(teamConfidence)}
              />
              <p className="teamconf__read">{ribbonReading(teamConfidence)}</p>
            </div>
          )}

          <div className="pane__body">
            {members.length === 0 ? (
              <div className="empty">
                아직 기여도를 계산할 활동 기록이 없습니다. 회의를 열고 업무를
                진행하면 여기서 근거와 함께 볼 수 있습니다.
              </div>
            ) : (
              members.map((member) => {
                const span = spans.find((s) => s.userId === member.user_id);
                // ⚠️ `?? 0` 은 **잴 수 없음(null)** 을 0 으로 접습니다 (결함 226).
                const points = span ? span.points : 0;
                const name = nameOf(member.user_id, people, formerPeople);
                // 사유는 **지우지 않고 한 자리에 모읍니다** — 팝오버 안에서
                // 원문 그대로 나옵니다. 요약하면 그게 곧 정보 손실입니다.
                const whyLines = [
                  /* ⚠️ **두 줄입니다** (결함 384). 앞은 팀 하나를 잰 값이고
                     (세 사람이 소수점까지 같습니다) 뒤는 이 사람의 값입니다
                     (23 · 14 · 18%p). 한 줄에 이으면 둘 다 이 사람 것으로
                     읽히고, 커버리지 100% 인 사람이 「신뢰도 낮음」을 자기
                     탓으로 읽습니다 — 끊긴 트랙의 주인은 다른 사람입니다.
                     글자는 `@lib` 한 벌: 레거시도 같은 함수를 부릅니다. */
                  teamConfidenceLine(member.confidence_label),
                  describeWidthNote(points),
                  ...readBeforeTheNumber(member),
                  ...integrityNotes(member),
                  ...(hasNoEvidence(member)
                    ? ['근거가 하나도 없는 숫자입니다 — 활동 기록이 이 사람에게 하나도 붙지 않았습니다.']
                    : []),
                  ...categoriesForDisplay(member)
                    .filter((c) => c.category !== 'code' && c.event_count === 0)
                    .map(
                      (c) =>
                        `${describeCategory(c.category)} 활동은 기록이 0건입니다 — 안 한 것인지 측정이 안 닿은 것인지는 팀이 압니다.`,
                    ),
                ];
                const memberTasks = tasksByMember.get(member.user_id) ?? { done: [], active: [] };
                const traceOpen = expandedTraceUid === member.user_id;
                const hasTrace =
                  memberTasks.done.length > 0 ||
                  memberTasks.active.length > 0 ||
                  processedMeetings.length > 0;
                return (
                  <article className="crow" key={member.user_id}>
                    <div className="crow__id">
                      <span className="crow__name">{name}</span>
                      <span className="crow__role">{roleOf(member, people)}</span>
                      {memberTasks.active.length > 0 && (
                        <span
                          className="crow__active-hint"
                          title="아직 완료 전이지만 배정되어 진행 중인 업무가 있습니다"
                        >
                          진행·예정 {memberTasks.active.length}건
                        </span>
                      )}
                    </div>

                    {/* 구간은 **글자가 주인공**입니다. 레인은 보조이고,
                        카드마다 자기 눈금을 가집니다 (v2 F1 · 조사 R3-4). */}
                    <div className="crow__range-cell">
                      {/* ⛔ **여기에 리본이 있었습니다** (결함 247·248).
                          247: 길이가 기여도에 비례해 세 줄이 막대그래프였습니다.
                          248: 길이를 고쳐 놓고 보니 세 리본이 **완전히 같았고**,
                          그럴 수밖에 없었습니다 — `confidence` 는 팀당 한 번
                          계산되는 값입니다(`contribution/scoring.py`). 팀에
                          대해 아는 것을 사람 이름으로 읽어 주던 것이라
                          **머리말로 한 번만** 올렸습니다. */}
                      <Stat value={describeRange(member)} label="기여 구간" />
                    </div>

                    {/* ⚠️ 예전에는 `신뢰도 낮음 · 모르는 폭 20%p` 였습니다. 앞을
                        떼고 수치만 남긴 이유는 **겹쳐서**가 아닙니다 — 불확실성
                        연구가 말하는 것은 겹침이 해롭다가 아니라, "낮음" 같은
                        **말은 사람마다 다른 확률로 번역된다**는 것입니다. 그래서
                        화면은 잰 값(20%p)을 앞세우고, "낮음" 은 사유 팝오버에
                        둡니다. 근거는 `design/redesign/06-텍스트-최소화-조사.md` R4. */}
                    <Stat value={describeWidth(points)} label="오차 범위" tone="unknown">
                      <Why about={`${name} — 이 숫자를 읽기 전에`} lines={whyLines} />
                    </Stat>

                    {/* 회의 → 업무 → 일정 준수. 0 은 `0`, 못 잰 것만 빈 고리. */}
                    <div className="crow__chain-wrap">
                      <Chain links={evidenceChain(member, projectId, latestReviewMeetingId)} />
                      {hasTrace && (
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm crow__trace-btn"
                          aria-expanded={traceOpen}
                          onClick={() =>
                            setExpandedTraceUid((prev) =>
                              prev === member.user_id ? null : member.user_id,
                            )
                          }
                        >
                          {traceOpen ? '근거 닫기 ▲' : '근거 추적 ▾'}
                        </button>
                      )}
                    </div>

                    {traceOpen && (
                      <div className="crow__trace" aria-label={`${name} 기여 근거 사슬`}>
                        <div className="crow__trace-group">
                          <span className="crow__trace-label">
                            완료 업무 ({memberTasks.done.length})
                          </span>
                          {memberTasks.done.length === 0 ? (
                            <span className="t12 faint">아직 완료된 업무가 없습니다.</span>
                          ) : (
                            <ul className="crow__trace-list">
                              {memberTasks.done.map((t) => (
                                <li key={t.id} className="crow__trace-item">
                                  <span className="crow__trace-title">
                                    #{t.id} {t.title}
                                  </span>
                                  {t.deadline && <span className="num faint t12">마감 {t.deadline}</span>}
                                  {t.origin ? (
                                    <Link
                                      to={`/meeting/${t.origin.meeting_id}/review`}
                                      className="crow__trace-link"
                                    >
                                      {meetingLabel(t.origin.meeting_title, t.origin.meeting_id)}
                                      {t.origin.evidence_utterance_ids.length > 0
                                        ? ` · 발언 #${t.origin.evidence_utterance_ids[0]}`
                                        : ''}{' '}
                                      원문 보기 →
                                    </Link>
                                  ) : (
                                    <span className="t12 faint">수동 등록 (자동 점수 미포함)</span>
                                  )}
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>

                        <div className="crow__trace-group">
                          <span className="crow__trace-label">
                            진행 중 · 예정 업무 ({memberTasks.active.length})
                          </span>
                          {memberTasks.active.length === 0 ? (
                            <span className="t12 faint">진행 중이거나 예정된 업무가 없습니다.</span>
                          ) : (
                            <ul className="crow__trace-list">
                              {memberTasks.active.map((t) => (
                                <li key={t.id} className="crow__trace-item">
                                  <span className="crow__trace-status">
                                    {describeStatus(t.status)}
                                  </span>
                                  <span className="crow__trace-title">
                                    #{t.id} {t.title}
                                  </span>
                                  {t.deadline && <span className="num faint t12">마감 {t.deadline}</span>}
                                  {t.origin && (
                                    <Link
                                      to={`/meeting/${t.origin.meeting_id}/review`}
                                      className="crow__trace-link"
                                    >
                                      출처 회의 원문 →
                                    </Link>
                                  )}
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>

                        {processedMeetings.length > 0 && (
                          <div className="crow__trace-group">
                            <span className="crow__trace-label">
                              회의 원문 · 녹음 바로가기 ({processedMeetings.length})
                            </span>
                            <div className="crow__trace-meetings">
                              {processedMeetings.slice(0, 4).map((mt) => (
                                <Link
                                  key={mt.meeting_id}
                                  to={`/meeting/${mt.meeting_id}/review`}
                                  className="crow__trace-link"
                                >
                                  {meetingLabel(mt.title, mt.meeting_id)} →
                                </Link>
                              ))}
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </article>
                );
              })
            )}
          </div>

          <div className="confirmbar">
            {/* 예전에는 여기 안내 한 문장(37자)과 아래 비활성 사유 한
                문장(33자)이 **같은 말을 두 번** 하고 있었습니다. 한 줄만
                남기고 전문은 `?` 로. */}
            {orderedFinals.length > 0 && (
              <p className="confirmbar__status status-ok" role="status">
                <strong>확정 완료</strong> · {describeFinals(orderedFinals, peopleLabels, unmeasured)}
              </p>
            )}
            <p className="confirmbar__notice">
              확정값은 팀이 정합니다
              <Why
                about="확정에 대해"
                lines={[
                  team.notice,
                  ...(orderedFinals.length > 0
                    ? [describeFinals(orderedFinals, peopleLabels, unmeasured)]
                    : []),
                ]}
              />
            </p>
            <div className="confirmbar__row">
              {/* ⚠️ 입력칸을 **자기 상자**에 담습니다 (결함 434). 사람이 스물셋이면
                  이 줄이 여덟 줄로 접혀 바가 창의 89% 를 먹었고, 「이 값으로
                  확정」 이 창 아래 78px 밖으로 나가 **마우스로는 못 눌렀습니다.**
                  바깥에 두면 버튼은 언제나 제자리에 남고, 넘치는 것은 여기서만
                  굴러갑니다. */}
              <div className="confirmbar__people">
              {members.map((member) => {
                const name = nameOf(member.user_id, people, formerPeople);
                const measured = !nothingMeasured(member);
                const rangeText = describeRange(member);
                const systemHint = systemLabel(systemValues.get(member.user_id), measured);
                return (
                  <label className="confirmbar__person" key={member.user_id}>
                    <span className="t13">{name}</span>
                    <span className="confirmbar__sys">참고 {rangeText}</span>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '4px' }}>
                      <input
                        id={`final-${member.user_id}`}
                        className="input input--num"
                        inputMode="decimal"
                        readOnly={confirmBlock === 'not-allowed'}
                        aria-readonly={confirmBlock === 'not-allowed' || undefined}
                        placeholder={measured ? systemHint : '직접 입력'}
                        aria-label={`${name} 확정값 (%) — 참고 구간 ${rangeText}`}
                        value={values[member.user_id] ?? ''}
                        onChange={(e) => {
                          if (confirmBlock === 'not-allowed') return;
                          if (confirm.isSuccess || confirm.isError) confirm.reset();
                          setDirty(true);
                          setValues((prev) => ({ ...prev, [member.user_id]: e.target.value }));
                        }}
                      />
                      <span className="num faint" style={{ fontSize: '12px', fontWeight: 600 }}>%</span>
                    </div>
                  </label>
                );
              })}
              </div>
              {members.length > 0 && (
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px', padding: '0 8px', flexWrap: 'wrap' }}>
                  <span className="t12" style={{ whiteSpace: 'nowrap' }}>
                    현재 합계: <strong className="num" style={{ fontWeight: 500, color: allFilled && !sumOff ? 'var(--c-ok)' : 'var(--c-ink)' }}>{effectiveSum.toFixed(1)}%</strong> / 100%
                  </span>
                  {allFilled ? (
                    !sumOff ? (
                      <span className="dc-badge dc-badge--ok" style={{ fontSize: '11px', padding: '1px 6px' }}>✓ 100% 합치</span>
                    ) : effectiveSum < 100 ? (
                      <span className="dc-badge dc-badge--warn" style={{ fontSize: '11px', padding: '1px 6px' }}>{(100 - effectiveSum).toFixed(1)}% 부족</span>
                    ) : (
                      <span className="dc-badge dc-badge--danger" style={{ fontSize: '11px', padding: '1px 6px' }}>{(effectiveSum - 100).toFixed(1)}% 초과</span>
                    )
                  ) : (
                    unfilled > 0 && <span className="t12 faint num" style={{ fontSize: '11px' }}>({unfilled}명 미입력)</span>
                  )}
                  {confirmBlock !== 'not-allowed' && members.some((m) => !nothingMeasured(m)) && (
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      title="각 팀원 칸에 참고 구간 기준값을 참고용으로 채워 넣습니다 (저장은 직접 확정 버튼을 눌러야 합니다)"
                      onClick={async () => {
                        const hasManual = Object.values(values).some((v) => v.trim() !== '');
                        if (hasManual) {
                          const ok = await confirmAction({
                            title: '참고값으로 채우기',
                            message: '이미 입력한 확정값을 시스템 참고값으로 덮어쓸까요?',
                            confirmLabel: '덮어쓰기',
                            tone: 'primary',
                          });
                          if (!ok) return;
                        }
                        if (confirm.isSuccess || confirm.isError) confirm.reset();
                        const next: Record<number, string> = {};
                        for (const m of members) {
                          const sys = systemValues.get(m.user_id);
                          if (!nothingMeasured(m) && sys !== undefined) {
                            next[m.user_id] = sys.toFixed(1);
                          }
                        }
                        setDirty(true);
                        setValues((prev) => ({ ...prev, ...next }));
                      }}
                    >
                      참고값 채우기
                    </button>
                  )}
                </div>
              )}
              <button
                type="button"
                className={`btn btn--primary${
                  confirmBlock !== null && confirmBlock !== 'sending' ? ' btn--unmet' : ''
                }`}
                aria-disabled={confirmBlock !== null}
                aria-describedby={confirmBlocked ?? undefined}
                onClick={() => {
                  if (confirmBlock === 'sending') return;
                  if (confirmBlock !== null) {
                    focusFirstGap();
                    return;
                  }
                  confirm.mutate(toPayload(drafts, systemValues, unmeasured));
                }}
              >
                이 값으로 확정
              </button>
            </div>
            {changed.length > 0 && (
              <div className="confirmbar__reasons">
                {changed.map((d) => {
                  const name = nameOf(d.user_id, people, formerPeople);
                  return (
                    <label className="confirmbar__reason" key={d.user_id}>
                      <span className="t12 muted">{name} 조정 사유</span>
                      <input
                        id={`reason-${d.user_id}`}
                        className="input"
                        readOnly={confirmBlock === 'not-allowed'}
                        aria-readonly={confirmBlock === 'not-allowed' || undefined}
                        placeholder="시스템 값과 다르게 정한 이유"
                        value={reasons[d.user_id] ?? ''}
                        onChange={(e) => {
                          if (confirmBlock === 'not-allowed') return;
                          setDirty(true);
                          setReasons((prev) => ({ ...prev, [d.user_id]: e.target.value }));
                        }}
                      />
                    </label>
                  );
                })}
              </div>
            )}
            {/* ⚠️ **맨 앞입니다** (결함 392) — 확정할 수 없는 사람에게 「3칸
                남음」부터 말하면 다 채우고 눌렀을 때야 403 을 만납니다.
                문장은 `@lib` 이 고릅니다(설정 화면의 관리자 전용 단추들이
                쓰는 그 문장). 버튼은 **지우지 않습니다** — 관리자에게
                부탁하면 되는 일인데 사라지면 「원래 없는 기능」으로
                읽힙니다(결함 316). */}
            {confirmBlock === 'not-allowed' && (
              <Problem id="confirm-not-allowed">{whyCannotConfirm({
                myRole,
                memberCount: members.length,
                unfilled,
                problems,
                blind,
              })}</Problem>
            )}
            {confirmBlock !== 'not-allowed' && !allFilled && members.length > 0 && (
              <span id="confirm-unfilled" className="visually-hidden">
                {unfilled}명의 확정값이 아직 입력되지 않았습니다.
              </span>
            )}
            {/* ⚠️ **꼬리를 여기 붙이지 마십시오.** 여기에 「— 사유 없는
                조정은 …」 이 박혀 있었고, 문제가 하나뿐인 동안은 읽혔습니다.
                범위 문제(결함 215)가 생기자 상관없는 꼬리가 그 뒤에
                붙었습니다. 문장은 문제를 만드는 곳(`problemsWith`)에
                함께 둡니다. */}
            {problems.length > 0 && (
              <Problem id="confirm-problems" tone="incomplete">
                {problems.join(' · ')}
              </Problem>
            )}
            {blind && <Problem id="confirm-blind">{BLIND_CONFIRM}</Problem>}
            {sumOff && (
              <Problem tone="incomplete">
                합계가 <span className="num">{effectiveSum.toFixed(1)}</span> 입니다 — 100이
                아니어도 확정할 수 있지만, 의도한 것인지 확인하세요.
              </Problem>
            )}
            {confirm.isSuccess && (
              <p className="confirmbar__notice" role="status">
                확정했습니다. 시스템 값과 확정값이 함께 기록에 남습니다.{' '}
                <Link to={appSecondaryHref('reports', projectId)}>
                  최종 기여도 보고서 만들기 →
                </Link>
              </p>
            )}
            {/* ⛔ **서버가 준 글자를 그대로 붙이고 있었습니다** (결함 283).
                `ApiError.message` 는 `detail` 이라, 사람에게는 아무 말도
                아닌 문장이 그대로 뜹니다. 게다가 무슨 일이 있었든 같은
                꼴이라 **할 일**을 말해 주지 못합니다 — 409(남이 먼저
                확정함)와 403(권한 없음)에 필요한 말이 서로 다릅니다.
                문구는 `@lib` 한 벌입니다. */}
            {confirm.isError && (
              <Problem>
                {describeActionFailure(
                  '기여도 확정',
                  confirm.error instanceof ApiError ? confirm.error.status : null,
                  confirm.error instanceof ApiError ? confirm.error.detail : null,
                )}
              </Problem>
            )}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
