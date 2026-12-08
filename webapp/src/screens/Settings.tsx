import { useEffect, useMemo, useRef, useState } from 'react';
import { NavLink, useNavigate, useParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { DiscordSelect } from '../components/SettingsModal.tsx';
import { DatePicker } from '../components/DatePicker.tsx';
import { Disclosure } from '../components/Disclosure.tsx';
import { readAutoConsent, writeAutoConsent } from '../lib/consentPrefs.ts';
import { withJosa } from '@lib/text/josa.ts';
import {
  useMe,
  useMembers,
  useProject,
  useSettingsMutations,
} from '../api/hooks.ts';
import type { Member } from '../api/types.ts';
import { ROLE_OPTIONS, problemWith, roleSummary, sumOf, toPayload } from '@lib/contribution/roles.ts';
import {
  cannotTellApartNote,
  labelInList,
  tellsApartInList,
} from '@lib/people/labels.ts';
import { describeRoles } from '@lib/contribution/roles.ts';
import {
  codeToCopy,
  inviteEmailProblem,
  titleProblem,
  unknownSectionNote,
  whyCannotCopyCode,
} from '@lib/project/setup.ts';
import { copySucceeded, copyText, describeCopy } from '@lib/ui/copy.ts';
import {
  LEAVE_CONFIRM,
  roleChoicesFor,
  canRemove,
  leaveBlockedBecause,
  manageBlockedBecause,
  roleLabel,
} from '@lib/project/roles.ts';
import { presenceLabel, worthShowing } from '@lib/project/presence.ts';
import { describeOutcome } from '@lib/privacy/deletion.ts';
import { describeActionFailure, describeLoadFailure } from '@lib/ui/load.ts';
import { whyCannotSave } from '@lib/ui/save.ts';
import {
  AVATAR_SIDE,
  MAX_BIO,
  PHOTO_NOTE,
  avatarToShow,
  bioProblem,
  coverCrop,
  photoProblem,
} from '@lib/profile/edit.ts';
import { ApiError } from '../api/client.ts';
import { Problem } from '../components/Problem.tsx';
import { confirmAction } from '../components/ConfirmDialog.tsx';

// 프로젝트 설정 — **상단 탭** + 아래 판 (지시서 03, v2 F11 로 갱신).
//
// ⚠️ 원래는 좌 서브내비 200px 이었습니다. 앱 레일 72px 옆에 세로 기둥을
// 하나 더 세우는 꼴이라 내용 영역이 272px 깎였고, 설정은 화면 하나인데
// 그럴 이유가 없었습니다.
//
// 성격이 다른 것을 같은 줄에 세우지 않습니다: 내 설정 / 프로젝트 / 위험 구역.
// "회의 열기" 는 설정이 아니라 행동이라 헤더로 올라갔습니다.

const SECTIONS = [
  { group: '내 설정', key: 'role', label: '역할 비중' },
  { group: '내 설정', key: 'profile', label: '내 정보' },
  { group: '프로젝트', key: 'members', label: '팀원' },
  { group: '프로젝트', key: 'general', label: '이름과 초대' },
] as const;

/** 아는 구역 — 탭에 선 것들과 위험 구역. **한 벌**입니다 (결함 266). */
const KNOWN_SECTIONS: readonly string[] = [...SECTIONS.map((s) => s.key), 'danger'];

const WHY_ONLY_ME =
  '남이 내 역할을 바꿀 수 있으면 그건 남의 점수를 바꾸는 일입니다. 역할 비중은 기여도 가중치라서, 본인만 고치고 고친 기록이 남습니다.';

function mutationError(e: unknown): string {
  if (e instanceof ApiError) return e.detail;
  if (e instanceof Error) return e.message;
  return '요청이 실패했습니다';
}

// ── 내 설정 > 역할과 비중 ─────────────────────────────────────
function RoleSection({ mine, save }: { mine: Member | undefined; save: ReturnType<typeof useSettingsMutations>['saveRole'] }) {
  const [edited, setEdited] = useState<Record<string, string> | null>(null);
  const [saved, setSaved] = useState(false);
  // 화면에서는 0~100% 정수로 보여 주고 서버 전송·검증 시에만 0.0~1.0 비율로 변환합니다.
  const currentPct: Record<string, string> =
    edited ??
    Object.fromEntries(
      ROLE_OPTIONS.map((o) => [o.key, String(Math.round((mine?.role_shares[o.key] ?? 0) * 100))]),
    );
  const shares = Object.fromEntries(
    Object.entries(currentPct).map(([k, v]) => {
      const n = v.trim() === '' ? 0 : Number(v);
      return [k, Number.isFinite(n) ? Number((n / 100).toFixed(4)) : Number.NaN];
    }),
  );
  const rawProblem = problemWith(shares);
  const pctSumRaw = Number((sumOf(shares) * 100).toFixed(1));
  const pctSumLabel = Number.isFinite(pctSumRaw)
    ? pctSumRaw % 1 === 0
      ? String(pctSumRaw)
      : pctSumRaw.toFixed(1)
    : '—';
  const problem =
    rawProblem !== null && rawProblem.includes('합이 1')
      ? `역할 비중 합계가 100%여야 합니다 (현재 ${pctSumLabel}%)`
      : rawProblem;
  const dirty = edited !== null;
  const roleBlocked = whyCannotSave({ problem, dirty, saving: save.isPending });
  const justSaved = saved && !dirty;

  return (
    <div className="sec">
      <h2 className="sec__title">역할 비중</h2>
      <p className="sec__lead">맡은 역할 비율을 합계 100%로 적어 주세요. 겸직이면 나눠 적을 수 있습니다.</p>
      {ROLE_OPTIONS.map((option) => (
        <div className="rolerow" key={option.key}>
          <span>{option.label}</span>
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: '4px' }}>
            <input
              className="input input--num"
              inputMode="numeric"
              id={option.key === ROLE_OPTIONS[0]?.key ? 'role-first' : undefined}
              aria-label={`${option.label} 비중 (%)`}
              value={currentPct[option.key] ?? '0'}
              onChange={(e) => {
                setSaved(false);
                setEdited({ ...currentPct, [option.key]: e.target.value });
              }}
            />
            <span className="num faint" style={{ fontSize: '12px', fontWeight: 600 }}>%</span>
          </div>
          <span className="rolerow__hint">{option.hint}</span>
        </div>
      ))}
      <div className="rolerow rolerow--sum">
        <span>합계</span>
        <span className="num">{Number.isFinite(pctSumRaw) ? `${pctSumLabel}%` : '—'}</span>
        <span className="rolerow__hint">현재 {roleSummary(mine?.role_shares) ?? '미정'}</span>
      </div>
      <div className="sec__row" style={{ marginTop: 'var(--sp-5)' }}>
        {/* ⚠️ `disabled` 가 아니라 `aria-disabled` 입니다 (결함 234).
            `disabled` 는 초점을 못 받아 **Tab 이 건너뜁니다** — 바로 옆에
            적힌 사유로 닿는 길이 없었습니다. 누르면 첫 비중 칸으로
            데려다 줍니다. */}
        <button
          type="button"
          className={`btn btn--primary${roleBlocked !== null ? ' btn--unmet' : ''}`}
          aria-disabled={roleBlocked !== null}
          aria-describedby={roleBlocked !== null ? 'role-problem' : undefined}
          onClick={() => {
            if (save.isPending) return;
            if (roleBlocked !== null) {
              document.getElementById('role-first')?.focus();
              return;
            }
            save.mutate(toPayload(shares), {
              onSuccess: () => {
                setEdited(null);
                setSaved(true);
              },
            });
          }}
        >
          저장
        </button>
        <Problem
          id="role-problem"
          tone="incomplete"
          inline
          srOnly={!dirty && roleBlocked === '바꾼 것이 없습니다'}
        >
          {justSaved && roleBlocked === '바꾼 것이 없습니다' ? null : roleBlocked}
        </Problem>
        {justSaved && <span className="status-ok" role="status">저장됐습니다</span>}
        <Problem inline>{save.isError ? mutationError(save.error) : null}</Problem>
      </div>
      <Disclosure summary="왜 나만 바꿀 수 있나요">
        <p>{WHY_ONLY_ME}</p>
      </Disclosure>
    </div>
  );
}

// ── 내 설정 > 내 정보 (홈에서 옮겨 옴 — 홈에 프로필 편집기가 있을 이유가 없음) ──
function ProfileSection({ save }: { save: ReturnType<typeof useSettingsMutations>['saveProfile'] }) {
  const { data: me } = useMe();
  const [name, setName] = useState<string | null>(null);
  const [bio, setBio] = useState<string | null>(null);
  const [avatar, setAvatar] = useState<string | null>(null);
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [photoError, setPhotoError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const photoInputRef = useRef<HTMLInputElement | null>(null);
  const nameValue = name ?? me?.name ?? '';
  const bioValue = bio ?? me?.bio ?? '';
  // 빈 글은 「지움」입니다 — 판단은 `@lib` (결함 265).
  const avatarValue = avatarToShow(avatar, me?.avatar ?? null);
  const nameBad =
    name !== null && (nameValue.trim().length < 1 || nameValue.trim().length > 80)
      ? '이름은 1~80자로 적어 주세요'
      : null;
  const pwBad =
    newPassword !== '' && currentPassword === ''
      ? '지금 비밀번호를 함께 적어 주세요'
      : newPassword !== '' && newPassword.length < 8
        ? '새 비밀번호는 8자 이상이어야 합니다'
        : null;
  const problem = nameBad ?? bioProblem(bioValue) ?? pwBad;
  const dirty = name !== null || bio !== null || avatar !== null || newPassword !== '';
  const profileBlocked = whyCannotSave({ problem, dirty, saving: save.isPending });

  const onFile = (file: File | undefined) => {
    if (!file) return;
    const bad = photoProblem(file);
    if (bad !== null) {
      setPhotoError(bad);
      return;
    }
    setPhotoError(null);
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const canvas = document.createElement('canvas');
      canvas.width = AVATAR_SIDE;
      canvas.height = AVATAR_SIDE;
      const { sx, sy, size } = coverCrop(img.width, img.height);
      canvas.getContext('2d')?.drawImage(img, sx, sy, size, size, 0, 0, AVATAR_SIDE, AVATAR_SIDE);
      setAvatar(canvas.toDataURL('image/png'));
      URL.revokeObjectURL(url);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      setPhotoError('이미지 파일을 읽지 못했습니다. PNG·JPEG·WebP 사진으로 다시 시도해 주세요.');
    };
    img.src = url;
  };

  return (
    <div className="sec">
      <h2 className="sec__title">내 정보</h2>
      <p className="sec__lead">팀원 목록과 회의 발언 옆에 표시됩니다.</p>
      <div className="sec__row" style={{ alignItems: 'flex-start' }}>
        {avatarValue !== null ? (
          <img className="member-row__avatar" style={{ width: 96, height: 96, flexBasis: 96 }} src={avatarValue} alt="내 프로필 사진" />
        ) : (
          <div
            className="member-row__avatar"
            style={{ width: 96, height: 96, flexBasis: 96, fontSize: 'var(--fs-26)' }}
            aria-label="사진 없음"
          >
            {(nameValue.trim()[0] ?? me?.name?.trim()[0] ?? '?').toUpperCase()}
          </div>
        )}
        <div style={{ flex: 1 }}>
          <div className="field">
            <span className="field__label">사진 — {PHOTO_NOTE}</span>
            <input
              ref={photoInputRef}
              type="file"
              accept="image/png,image/jpeg,image/webp"
              className="visually-hidden"
              aria-label="프로필 사진 선택"
              onChange={(e) => {
                onFile(e.target.files?.[0]);
                e.target.value = '';
              }}
            />
            <div className="sec__row" style={{ gap: 'var(--sp-2)', marginTop: 'var(--sp-2)' }}>
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                onClick={() => photoInputRef.current?.click()}
              >
                사진 선택
              </button>
              {avatarValue !== null && (
                <button
                  type="button"
                  className="btn btn--danger-quiet btn--sm"
                  onClick={() => {
                    setPhotoError(null);
                    setSaved(false);
                    setAvatar('');
                  }}
                >
                  사진 지우기
                </button>
              )}
            </div>
          </div>
          <Problem>{photoError}</Problem>
        </div>
      </div>
      <label className="field" style={{ marginTop: 'var(--sp-5)' }}>
        <span className="field__label">이름</span>
        <input
          className="input"
          value={nameValue}
          onChange={(e) => { setSaved(false); setName(e.target.value); }}
          maxLength={80}
        />
      </label>
      <label className="field" style={{ marginTop: 'var(--sp-4)' }}>
        <span className="field__label">
          자기소개 <span className="num">{bioValue.length}/{MAX_BIO}</span>
        </span>
        <textarea
          className="textarea"
          rows={3}
          value={bioValue}
          onChange={(e) => { setSaved(false); setBio(e.target.value); }}
        />
      </label>
      <div className="two-col" style={{ marginTop: 'var(--sp-4)', gap: 'var(--sp-4)' }}>
        <label className="field">
          <span className="field__label">지금 비밀번호 (비밀번호 변경 시)</span>
          <input
            type="password"
            className="input"
            autoComplete="current-password"
            value={currentPassword}
            onChange={(e) => { setSaved(false); setCurrentPassword(e.target.value); }}
            placeholder="바꾸지 않으면 비워 두세요"
          />
        </label>
        <label className="field">
          <span className="field__label">새 비밀번호 (8자 이상)</span>
          <input
            type="password"
            className="input"
            autoComplete="new-password"
            value={newPassword}
            onChange={(e) => { setSaved(false); setNewPassword(e.target.value); }}
            placeholder="바꾸지 않으면 비워 두세요"
          />
        </label>
      </div>
      <div className="sec__row">
        {/* 결함 234 — `disabled` 는 초점을 못 받습니다. */}
        <button
          type="button"
          className={`btn btn--primary${profileBlocked !== null ? ' btn--unmet' : ''}`}
          aria-disabled={profileBlocked !== null}
          aria-describedby={profileBlocked !== null ? 'profile-problem' : undefined}
          onClick={() => {
            if (save.isPending) return;
            if (profileBlocked !== null) return;
            const payload: {
              bio?: string;
              avatar?: string;
              name?: string;
              current_password?: string;
              new_password?: string;
            } = {};
            if (name !== null) payload.name = nameValue.trim();
            if (bio !== null) payload.bio = bio;
            if (avatar !== null) payload.avatar = avatar;
            if (newPassword !== '') {
              payload.current_password = currentPassword;
              payload.new_password = newPassword;
            }
            save.mutate(payload, {
              onSuccess: () => {
                setName(null);
                setBio(null);
                setAvatar(null);
                setCurrentPassword('');
                setNewPassword('');
                setSaved(true);
              },
            });
          }}
        >
          저장
        </button>
        {/* ⚠️ `aria-describedby` 가 **없는 id 를 가리키면** 낭독기에는
            아무 말도 안 됩니다 — 사유가 없는 것보다 나쁩니다. 처음에
            이 자리를 안 만들어 놓고 가리켰습니다 (결함 234). */}
        <Problem
          id="profile-problem"
          tone="incomplete"
          inline
          srOnly={!dirty && profileBlocked === '바꾼 것이 없습니다'}
        >
          {saved && !dirty && profileBlocked === '바꾼 것이 없습니다' ? null : profileBlocked}
        </Problem>
        {dirty && profileBlocked === null && (
          <span className="t12 muted" role="status">
            변경 사항이 있습니다 — 저장을 눌러야 반영됩니다
          </span>
        )}
        {saved && !dirty && <span className="status-ok" role="status">저장됐습니다</span>}
        <Problem inline>{save.isError ? mutationError(save.error) : null}</Problem>
      </div>
    </div>
  );
}

// ── 프로젝트 > 팀원 ─────────────────────────────────────────────
/**
 * 팀원 — 등급 보기 · 바꾸기 · 내보내기 (`PROJECT-003`·`PROJECT-004`).
 *
 * ## ⚠️ 판단은 처음부터 있었는데 이 화면만 안 불렀습니다
 *
 * `@lib/project/roles.ts` 에 `roleLabel`·`canChangeRoleOf`·
 * `roleChoicesFor`·`canRemove`·`leaveBlockedBecause` 가 전부 있고 검사도
 * 붙어 있습니다. 레거시 화면(`demo/project.tsx`)은 그걸 부르고 등급
 * `<select>` 와 내보내기 버튼을 그렸는데, **리디자인 SPA 는 이름과 기여도
 * 가중치만 그렸습니다.** 레거시가 부르고 있어서 "아무도 안 쓰는 export"
 * 가드도 조용히 통과했습니다 — 결함 197 과 똑같은 모양이고, 이번이 네
 * 번째입니다.
 *
 * 그 동안 소유자·관리자가 SPA 안에서 할 수 없던 것:
 * 누가 어떤 등급인지 보기 · 팀원을 올리고 내리기 · 팀원 내보내기.
 *
 * ⚠️ **막는 것은 지우지 않고 이유를 말합니다.** 없어진 버튼은 "이 화면은
 *    그걸 못 한다" 가 아니라 "고장 났다" 로 읽힙니다.
 */
function MembersSection({
  members,
  myUserId,
  myRole,
  leave,
  changeRole,
  removeMember,
}: {
  members: Member[];
  myUserId: number | undefined;
  /** 내 권한. **한 벌만** 만듭니다 — 두 곳에서 각자 구하면 한쪽만 고쳐집니다. */
  myRole: string | null | undefined;
  leave: ReturnType<typeof useSettingsMutations>['leave'];
  changeRole: ReturnType<typeof useSettingsMutations>['changeRole'];
  removeMember: ReturnType<typeof useSettingsMutations>['removeMember'];
}) {
  const navigate = useNavigate();
  const [memberNote, setMemberNote] = useState<string | null>(null);
  // ⭐ 이름순 고정 — 점수 관련 정보는 여기 없습니다.
  const ordered = [...members].sort(
    (a, b) => a.name.localeCompare(b.name, 'ko') || a.user_id - b.user_id,
  );
  // ⚠️ 나가기가 막히는 이유는 **누르기 전에** 말합니다. 예전에는 누른 뒤
  //    서버 409 로만 나왔습니다.
  const leaveBlocked = leaveBlockedBecause(myRole, members.map((x) => x.project_role));

  return (
    <div className="sec">
      <h2 className="sec__title">팀원 {members.length}명</h2>
      {memberNote !== null && (
        <p className="status-ok" role="status" style={{ marginBottom: 'var(--sp-3)' }}>
          {memberNote}
        </p>
      )}
      {ordered.map((member) => {
        const isMe = member.user_id === myUserId;
        // 고를 것이 하나도 없으면 안 그립니다 (결함 362) — 판단은 `@lib`.
        const canGive = roleChoicesFor(myRole, member.project_role, { isMe });
        const mayRemove = canRemove(myRole, member.project_role, { isMe });
        const memberLabel = labelInList(member, ordered);
        return (
          <div className="member-row" key={member.user_id}>
            {member.avatar !== null ? (
              <img className="member-row__avatar" src={member.avatar} alt="" />
            ) : (
              <span className="member-row__avatar" aria-hidden="true">
                {(member.name.trim()[0] ?? '?').toUpperCase()}
              </span>
            )}
            <div>
              <div className="member-row__name">
                {/* ⭐ 같은 이름이 둘이면 손잡이를 붙입니다 (결함 345) —
                    이 줄 오른쪽 끝이 「내보내기」입니다. */}
                {memberLabel}
                {/* 등급은 **글자**입니다. 색이나 길이로 줄 세우지 않습니다. */}
                <span className="member-row__rank">{roleLabel(member.project_role)}</span>
                {worthShowing(member.presence) && (
                  <span className="presence">● {presenceLabel(member.presence)}</span>
                )}
              </div>
              <div className="member-row__roles">{describeRoles(member.role_shares)}</div>
              {/* 이름표를 붙여도 두 줄이 똑같은 경우 (둘 다 GitHub 미연결).
                  막지는 않고 사실만 적습니다 — 시스템은 판정하지 않습니다. */}
              {!tellsApartInList(member, ordered) && (
                <div className="t12 muted">{cannotTellApartNote()}</div>
              )}
              {member.bio !== null && member.bio !== '' && <div className="t12 muted">{member.bio}</div>}
            </div>
            {canGive.length > 0 && (
              <div className="member-row__act" style={{ minWidth: '132px' }}>
                <span className="vh">{memberLabel} 등급</span>
                <DiscordSelect
                  compact
                  disabled={changeRole.isPending}
                  ariaLabel={`${memberLabel} 등급`}
                  value={member.project_role}
                  onChange={(val) => {
                    setMemberNote(null);
                    changeRole.mutate(
                      { userId: member.user_id, role: val },
                      {
                        onSuccess: () =>
                          setMemberNote(`${memberLabel} 님의 등급을 ${withJosa(roleLabel(val), '으로로')} 바꿨습니다.`),
                      },
                    );
                  }}
                  options={[
                    ...(!canGive.includes(member.project_role as (typeof canGive)[number])
                      ? [{ value: member.project_role, label: roleLabel(member.project_role) }]
                      : []),
                    ...canGive.map((r) => ({ value: r, label: roleLabel(r) })),
                  ]}
                />
              </div>
            )}
            {mayRemove && (
              /* ⛔ **화면에서 제일 약한 것이 제일 위험한 행동이었습니다**
                 (결함 257). 재 보니 `--text-muted`(본문 글자와 같은 색)에
                 테두리도 배경도 없었고, 같은 화면의 「내 녹음 지우기」만
                 빨강이었습니다. 색은 위험, 무게는 조용으로 갑니다. */
              <button
                type="button"
                className="btn btn--danger-quiet btn--sm"
                disabled={removeMember.isPending}
                onClick={async () => {
                  const ok = await confirmAction({
                    title: '팀원 내보내기',
                    message: `${memberLabel} 님을 이 프로젝트에서 내보냅니다. 그 사람이 한 일(업무·발언·기여 기록)은 그대로 남습니다.`,
                    confirmLabel: '내보내기',
                    tone: 'danger',
                  });
                  if (ok) {
                    setMemberNote(null);
                    removeMember.mutate(member.user_id, {
                      onSuccess: () => setMemberNote(`${memberLabel} 님을 프로젝트에서 내보냈습니다.`),
                    });
                  }
                }}
              >
                내보내기
              </button>
            )}
            {myRole === 'owner' && !isMe && member.project_role !== 'owner' && (
              <button
                type="button"
                className="btn btn--secondary btn--sm"
                disabled={changeRole.isPending}
                onClick={async () => {
                  const ok = await confirmAction({
                    title: '소유자 권한 부여',
                    message: `${memberLabel} 님에게 소유자 권한을 부여합니다. 공동 소유자가 되면 기존 소유자도 프로젝트를 나가거나 등급을 조정할 수 있습니다. 계속할까요?`,
                    confirmLabel: '권한 부여',
                    tone: 'primary',
                  });
                  if (ok) {
                    setMemberNote(null);
                    changeRole.mutate(
                      { userId: member.user_id, role: 'owner' },
                      {
                        onSuccess: () =>
                          setMemberNote(`${memberLabel} 님에게 소유자 권한을 부여했습니다.`),
                      },
                    );
                  }
                }}
              >
                소유권 넘기기
              </button>
            )}
          </div>
        );
      })}
      <Problem>
        {changeRole.isError
          ? mutationError(changeRole.error)
          : removeMember.isError
            ? mutationError(removeMember.error)
            : null}
      </Problem>
      <div style={{ marginTop: 'var(--sp-6)' }}>
        <button
          type="button"
          className={`btn btn--secondary${leaveBlocked !== null ? ' btn--unmet' : ''}`}
          aria-disabled={leaveBlocked !== null}
          aria-describedby={leaveBlocked !== null ? 'leave-why' : undefined}
          onClick={async () => {
            if (leaveBlocked !== null) return;
            if (leave.isPending) return;
            const ok = await confirmAction({
              title: '프로젝트 나가기',
              message: LEAVE_CONFIRM,
              confirmLabel: '나가기',
              tone: 'danger',
            });
            if (ok) {
              leave.mutate(undefined, { onSuccess: () => navigate('/') });
            }
          }}
        >
          이 프로젝트에서 나가기
        </button>
        <Problem id="leave-why" tone="incomplete">
          {leaveBlocked}
        </Problem>
        <Problem>{leave.isError ? mutationError(leave.error) : null}</Problem>
      </div>
    </div>
  );
}

// ── 프로젝트 > 이름과 초대 ──────────────────────────────────────
function GeneralSection({
  title,
  inviteCode,
  startedAt,
  deadline,
  status,
  save,
  rotate,
  sendInvite,
  myRole,
}: {
  title: string;
  inviteCode: string;
  startedAt: string | null | undefined;
  deadline: string | null | undefined;
  status: string | null | undefined;
  /** 내 권한. **관리자만 되는 일**을 막을 때 씁니다 (결함 225). */
  myRole: string | null | undefined;
  save: ReturnType<typeof useSettingsMutations>['saveProject'];
  rotate: ReturnType<typeof useSettingsMutations>['rotateInvite'];
  sendInvite: ReturnType<typeof useSettingsMutations>['sendEmailInvite'];
}) {
  const [value, setValue] = useState<string | null>(null);
  const [startVal, setStartVal] = useState<string | null>(null);
  const [deadlineVal, setDeadlineVal] = useState<string | null>(null);
  const [statusVal, setStatusVal] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const input = value ?? title;
  const startInput = startVal ?? startedAt ?? '';
  const deadlineInput = deadlineVal ?? deadline ?? '';
  const statusInput = statusVal ?? status ?? 'active';
  const problem = titleProblem(input);
  const dateProblem =
    startInput !== '' && deadlineInput !== '' && startInput > deadlineInput
      ? '마감일은 시작일 이후여야 합니다'
      : null;
  /* ⚠️ 관리자만 되는 일 — 판단은 `@lib/project/roles.ts` 에 처음부터
     있었고 이 화면만 안 불렀습니다 (결함 225). */
  const renameBlocked = manageBlockedBecause(myRole, '프로젝트 이름 바꾸기');
  const dirty = value !== null || startVal !== null || deadlineVal !== null || statusVal !== null;
  const titleBlocked = whyCannotSave({
    noPermission: renameBlocked,
    problem: (value !== null ? problem : null) ?? dateProblem,
    dirty,
    saving: save.isPending,
  });
  const rotateBlocked = manageBlockedBecause(myRole, '초대 코드 새로 만들기');
  // 표시용 글자가 아니라 **데이터**에서 만듭니다 (결함 71).
  const copyTarget = codeToCopy(inviteCode);
  // 막는 것은 `aria-disabled` 라 **사유가 있어야** 합니다 (결함 234).
  const copyBlocked = whyCannotCopyCode(inviteCode);
  const [copyLabel, setCopyLabel] = useState('코드 복사');
  const copyTimerRef = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    },
    [],
  );
  const [copyNote, setCopyNote] = useState<string | null>(null);
  const [inviteEmail, setInviteEmail] = useState('');
  const [emailTouched, setEmailTouched] = useState(false);
  const [inviteNote, setInviteNote] = useState<string | null>(null);
  const [inviteFailNote, setInviteFailNote] = useState<string | null>(null);
  const emailInvitePerm = manageBlockedBecause(myRole, '이메일 초대 보내기');
  const emailProblem = inviteEmail !== '' ? inviteEmailProblem(inviteEmail) : null;
  const emailInviteBlocked = whyCannotSave({
    noPermission: emailInvitePerm,
    problem: inviteEmail === '' ? '이메일을 입력하세요' : emailProblem,
    saving: sendInvite.isPending,
  });
  return (
    <div className="sec">
      <h2 className="sec__title">이름과 초대</h2>
      <label className="field">
        <span className="field__label">프로젝트 이름</span>
        <input
          className="input"
          id="title-input"
          readOnly={renameBlocked !== null}
          aria-readonly={renameBlocked !== null || undefined}
          aria-invalid={problem !== null && value !== null}
          aria-describedby="title-problem"
          value={input}
          onChange={(e) => {
            if (renameBlocked !== null) return;
            setSaved(false);
            setValue(e.target.value);
          }}
        />
      </label>
      <div className="two-col" style={{ marginTop: 'var(--sp-4)', gap: 'var(--sp-4)' }}>
        <div className="field">
          <span className="field__label">프로젝트 시작일</span>
          {renameBlocked !== null ? (
            <input
              className="input"
              id="project-start-date"
              readOnly
              aria-readonly="true"
              aria-label="프로젝트 시작일"
              value={startInput || '미정'}
            />
          ) : (
            <DatePicker
              id="project-start-date"
              ariaLabel="프로젝트 시작일"
              value={startInput || null}
              onChange={(v) => {
                setSaved(false);
                setStartVal(v ?? '');
              }}
            />
          )}
        </div>
        <div className="field">
          <span className="field__label">프로젝트 마감일 (달력·일정 진단에 반영)</span>
          {renameBlocked !== null ? (
            <input
              className="input"
              id="project-deadline-date"
              readOnly
              aria-readonly="true"
              aria-label="프로젝트 마감일"
              value={deadlineInput || '미정'}
            />
          ) : (
            <DatePicker
              id="project-deadline-date"
              ariaLabel="프로젝트 마감일"
              value={deadlineInput || null}
              onChange={(v) => {
                setSaved(false);
                setDeadlineVal(v ?? '');
              }}
            />
          )}
        </div>
      </div>
      <div className="field" style={{ marginTop: 'var(--sp-4)' }}>
        <span className="field__label">프로젝트 상태</span>
        {renameBlocked !== null ? (
          <p className="t13 muted" style={{ margin: 0 }}>
            {statusInput === 'finished' ? '종료됨' : '진행 중'}
          </p>
        ) : (
          <div className="sec__row" style={{ gap: 'var(--sp-4)', alignItems: 'center' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 'var(--sp-2)', cursor: 'pointer' }}>
              <input
                type="radio"
                name="project-status"
                value="active"
                checked={statusInput === 'active'}
                onChange={() => {
                  setSaved(false);
                  setStatusVal('active');
                }}
              />
              <span>진행 중</span>
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 'var(--sp-2)', cursor: 'pointer' }}>
              <input
                type="radio"
                name="project-status"
                value="finished"
                checked={statusInput === 'finished'}
                onChange={() => {
                  setSaved(false);
                  setStatusVal('finished');
                }}
              />
              <span>종료됨</span>
            </label>
          </div>
        )}
        {statusInput === 'finished' && (
          <p className="t12 muted" style={{ marginTop: 'var(--sp-2)' }}>
            종료됨으로 저장하면 달력 지연 표시가 중단되며, 남아 있는 임시 음성 자료가 정리됩니다.
          </p>
        )}
      </div>
      <div className="sec__row" style={{ marginTop: 'var(--sp-5)' }}>
        <button
          type="button"
          className={`btn btn--primary${titleBlocked !== null ? ' btn--unmet' : ''}`}
          aria-disabled={titleBlocked !== null}
          aria-describedby={titleBlocked !== null ? 'title-problem' : undefined}
          onClick={async () => {
            if (save.isPending) return;
            if (titleBlocked !== null) {
              document.getElementById('title-input')?.focus();
              return;
            }
            if (statusInput === 'finished' && status !== 'finished') {
              const ok = await confirmAction({
                title: '프로젝트 종료',
                message: '프로젝트를 종료 상태로 전환하면 달력 지연 표시가 중단되고 남아 있는 임시 음성 자료가 정리됩니다. 계속할까요?',
                confirmLabel: '종료',
                tone: 'danger',
              });
              if (!ok) return;
            }
            const patch: {
              title?: string;
              started_at?: string | null;
              deadline?: string | null;
              status?: string;
            } = {};
            if (value !== null) patch.title = input.trim();
            if (startVal !== null) patch.started_at = startInput || null;
            if (deadlineVal !== null) patch.deadline = deadlineInput || null;
            if (statusVal !== null) patch.status = statusInput;
            save.mutate(patch, {
              onSuccess: () => {
                setValue(null);
                setStartVal(null);
                setDeadlineVal(null);
                setStatusVal(null);
                setSaved(true);
              },
            });
          }}
        >
          저장
        </button>
        <Problem
          id="title-problem"
          tone="incomplete"
          inline
          srOnly={!dirty && renameBlocked === null && titleBlocked === '바꾼 것이 없습니다'}
        >
          {saved && !dirty && titleBlocked === '바꾼 것이 없습니다' ? null : titleBlocked}
        </Problem>
        {saved && !dirty && <span className="status-ok" role="status">저장됐습니다</span>}
      </div>
      <h3 className="pane__title" style={{ margin: 'var(--sp-6) 0 var(--sp-3)' }}>
        팀원 초대
      </h3>
      <div>
        <span className="invite-code">{inviteCode === '' ? '(없음)' : inviteCode}</span>
      </div>
      <div className="sec__row">
        {/* ⛔ **복사 단추가 없었습니다** (결함 264). 이 패널이 하는 일은
            코드를 **남에게 보내는 것**인데, 손으로 옮겨 적어야 했습니다.
            `@lib/ui/copy.ts` 와 `codeToCopy` 는 진작 있었고 레거시 화면은
            부르고 있었습니다 — SPA 로 옮기며 빠진 자리입니다.
            ⚠️ 안 됐을 때 그렇다고 말합니다(결함 81): `http://` 로 열면
            `navigator.clipboard` 가 아예 없습니다. */}
        <button
          type="button"
          className={`btn btn--secondary${copyBlocked !== null ? ' btn--unmet' : ''}`}
          aria-disabled={copyBlocked !== null}
          aria-describedby={copyBlocked !== null ? 'copy-blocked' : undefined}
          onClick={() => {
            if (copyTarget === null) return;
            void copyText(copyTarget, navigator.clipboard).then((outcome) => {
              if (copySucceeded(outcome)) {
                setCopyNote(null);
                setCopyLabel(describeCopy(outcome, '코드'));
                if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
                copyTimerRef.current = window.setTimeout(() => {
                  setCopyLabel('코드 복사');
                  copyTimerRef.current = null;
                }, 1500);
                return;
              }
              // 실패 이유는 버튼이 아니라 아래 줄에 적습니다 — 버튼 글자를
              // 길게 만들면 옆의 「코드 새로 만들기」와 겹칩니다 (결함 77).
              setCopyNote(describeCopy(outcome, '코드'));
            });
          }}
        >
          {copyLabel}
        </button>
        <button
          type="button"
          className={`btn btn--secondary${rotateBlocked !== null ? ' btn--unmet' : ''}`}
          disabled={rotate.isPending}
          aria-disabled={rotateBlocked !== null}
          aria-describedby={rotateBlocked !== null ? 'rotate-blocked' : undefined}
          onClick={() => {
            if (rotateBlocked !== null) return;
            rotate.mutate();
          }}
        >
          코드 새로 만들기
        </button>
      </div>
      <Disclosure summary="코드를 새로 만들면 어떻게 되나요">
        <p>이전 코드는 그 즉시 무효가 됩니다. 이미 들어온 팀원은 그대로 남습니다.</p>
      </Disclosure>
      <div className="field" style={{ marginTop: 'var(--sp-5)' }}>
        <label className="field__label" htmlFor="invite-email-input">
          이메일로 초대 보내기
        </label>
        <div className="sec__row">
          <input
            className="input"
            id="invite-email-input"
            type="email"
            readOnly={emailInvitePerm !== null}
            aria-readonly={emailInvitePerm !== null || undefined}
            placeholder="teammate@example.com"
            value={inviteEmail}
            onBlur={() => {
              if (inviteEmail !== '') setEmailTouched(true);
            }}
            onChange={(e) => {
              if (emailInvitePerm !== null) return;
              setInviteEmail(e.target.value);
              setInviteNote(null);
              setInviteFailNote(null);
            }}
          />
          <button
            type="button"
            className={`btn btn--secondary${emailInviteBlocked !== null ? ' btn--unmet' : ''}`}
            aria-disabled={emailInviteBlocked !== null}
            aria-describedby={emailInviteBlocked !== null ? 'invite-email-blocked' : undefined}
            onClick={() => {
              if (sendInvite.isPending) return;
              if (emailInviteBlocked !== null) {
                setEmailTouched(true);
                document.getElementById('invite-email-input')?.focus();
                return;
              }
              setInviteNote(null);
              setInviteFailNote(null);
              sendInvite.mutate(inviteEmail.trim(), {
                onSuccess: (res) => {
                  if (res.sent) {
                    setInviteEmail('');
                    setEmailTouched(false);
                    setInviteFailNote(null);
                    setInviteNote(res.message);
                  } else {
                    setInviteNote(null);
                    setInviteFailNote(res.message || '초대 메일을 보내지 못했습니다');
                  }
                },
              });
            }}
          >
            {sendInvite.isPending ? '보내는 중…' : '초대 메일 보내기'}
          </button>
        </div>
      </div>
      <Problem
        id="invite-email-blocked"
        tone="incomplete"
        srOnly={!emailTouched && emailInvitePerm === null && inviteEmail === ''}
      >
        {emailInviteBlocked}
      </Problem>
      {inviteNote !== null && <p className="status-ok" role="status">{inviteNote}</p>}
      <Problem>
        {sendInvite.isError ? mutationError(sendInvite.error) : inviteFailNote}
      </Problem>
      <Problem id="copy-blocked" tone="incomplete">{copyBlocked}</Problem>
      <Problem>{copyNote}</Problem>
      <Problem id="rotate-blocked" tone="incomplete">{rotateBlocked}</Problem>
      {/* ⚠️ **`rotate` 만 실패를 말할 자리가 없었습니다** (결함 225). 결함
          218 의 훑기 가드가 이걸 놓쳤는데, 그 가드가 **다음 600자 안의 다른
          mutate 의 `onError`** 를 보고 통과시켰기 때문입니다. */}
      <Problem>{rotate.isError ? mutationError(rotate.error) : null}</Problem>
      <Problem>{save.isError ? mutationError(save.error) : null}</Problem>
    </div>
  );
}

// ── 위험 구역 > 내 녹음 지우기 ──────────────────────────────────
function DangerSection({ revoke }: { revoke: ReturnType<typeof useSettingsMutations>['revokeMyData'] }) {
  const [autoConsent, setAutoConsent] = useState<boolean>(() => readAutoConsent());
  const [autoConsentNote, setAutoConsentNote] = useState<string | null>(null);
  return (
    <div className="sec">
      <h2 className="sec__title">내 녹음 지우기</h2>
      <p className="sec__lead">
        이 프로젝트에 남아 있는 내 목소리를 지웁니다. 개인정보 삭제
        요청권(개인정보보호법 제36조)입니다.
      </p>
      <div
        className="notice"
        style={{
          marginBottom: 'var(--sp-5)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 'var(--sp-3)',
          flexWrap: 'wrap',
        }}
      >
        <div>
          <strong className="t13">회의 녹음 자동 동의 (이 브라우저)</strong>
          <p className="t12 muted" style={{ margin: '2px 0 0' }}>
            {autoConsent
              ? '현재 켜져 있습니다 — 회의실 입장 시 녹음·텍스트 변환 동의가 자동으로 제출됩니다.'
              : '꺼져 있습니다 — 매 회의마다 직접 녹음 동의를 확인합니다.'}
          </p>
        </div>
        <button
          type="button"
          className="btn btn--secondary btn--sm"
          onClick={() => {
            const next = !autoConsent;
            writeAutoConsent(next);
            setAutoConsent(next);
            setAutoConsentNote(
              next
                ? '회의 녹음 자동 동의를 켰습니다.'
                : '회의 녹음 자동 동의를 해제했습니다. 다음 회의부터 직접 확인합니다.',
            );
          }}
        >
          {autoConsent ? '자동 동의 해제' : '자동 동의 켜기'}
        </button>
      </div>
      {autoConsentNote && (
        <p className="status-ok t12" role="status" style={{ marginBottom: 'var(--sp-4)' }}>
          {autoConsentNote}
        </p>
      )}
      <div className="two-col">
        <div>
          <h4>지워지는 것</h4>
          <ul>
            <li>내 목소리가 녹음된 원본 오디오 파일</li>
            <li>이전 버전에서 남은 음성 특징 자료(있는 경우)</li>
          </ul>
        </div>
        <div>
          <h4>남는 것</h4>
          <ul>
            <li>회의록의 발언 텍스트</li>
            <li>칸반 업무와 기여 기록</li>
          </ul>
        </div>
      </div>
      <Disclosure summary="기여도는 어떻게 되나요">
        <p>
          회의 발언 텍스트와 업무 활동은 남으므로 기여도 계산은 그대로
          이어집니다. 다만 지운 뒤의 회의는 내 녹음이 없어 회의 기여를 재지
          못할 수 있고, 그 구간은 0이 아니라 “측정하지 못했다”로 남습니다.
        </p>
      </Disclosure>
      <div style={{ marginTop: 'var(--sp-6)' }}>
        <button
          type="button"
          className="btn btn--danger"
          disabled={revoke.isPending}
          onClick={async () => {
            const ok = await confirmAction({
              title: '내 녹음 데이터 삭제',
              message: '이 프로젝트에 저장된 내 녹음 원본 데이터를 지웁니다. 되돌릴 수 없습니다. 계속할까요?',
              confirmLabel: '삭제',
              tone: 'danger',
            });
            if (ok) {
              revoke.mutate();
            }
          }}
        >
          내 녹음 데이터 지우기
        </button>
      </div>
      {/* ⚠️ **결과 문구를 여기서 짓지 않습니다.**
          예전에는 이 자리에서 손으로 "원본 N건 · 성문 N건을 지웠습니다" 를
          찍었고, 그래서 **0건일 때도 "지웠습니다"** 라고 했습니다. 지울
          음성 자료가 애초에 없던 사람이 지워진 줄 알게 되는 것입니다 —
          개인정보보호법 제36조 삭제 요청의 결과 보고인데.

          판단(`describeOutcome`)은 처음부터 `@lib/privacy/deletion.ts` 에
          있었고 "0건을 성공으로만 답하지 않습니다" 라고 못까지 박아
          뒀는데, 레거시 화면만 그걸 부르고 있었습니다 — 결함 197 과 같은
          모양이고 이번이 다섯 번째입니다. */}
      {revoke.isSuccess &&
        (() => {
          const outcome = describeOutcome(revoke.data);
          return (
            <div className="notice" style={{ marginTop: 'var(--sp-5)' }} role="status">
              <p>{outcome.text}</p>
              {revoke.data.kept.map((k) => (
                <p className="t12" key={k}>
                  {k}
                </p>
              ))}
            </div>
          );
        })()}
      <Problem>{revoke.isError ? mutationError(revoke.error) : null}</Problem>
    </div>
  );
}

export default function Settings() {
  const params = useParams();
  const rawProjectId = Number(params['projectId']);
  const projectId =
    Number.isInteger(rawProjectId) && rawProjectId > 0 ? rawProjectId : undefined;
  const section = params['section'] ?? 'role';
  const project = useProject(projectId);
  const membersQuery = useMembers(projectId);
  const { data: me } = useMe();
  const m = useSettingsMutations(projectId);

  const members = useMemo(() => membersQuery.data ?? [], [membersQuery.data]);
  const mine = members.find((member) => member.user_id === me?.user_id);
  const myRole = membersQuery.isSuccess ? (mine?.project_role ?? null) : undefined;

  const loadError = project.error ?? membersQuery.error;
  const cannotLoad =
    projectId === undefined
      ? describeLoadFailure('프로젝트', 404)
      : loadError == null
        ? null
        : describeLoadFailure(
            '프로젝트',
            loadError instanceof ApiError ? loadError.status : null,
          );
  const isLoading =
    projectId !== undefined &&
    cannotLoad === null &&
    (project.isPending || membersQuery.isPending);

  const groups = [...new Set(SECTIONS.map((s) => s.group))];

  return (
    <AppShell
      title="설정"
      meta={
        project.data?.title ? (
          <span className="meta-chips">
            <span className="meta-chip">{project.data.title}</span>
          </span>
        ) : undefined
      }
      docTitle={project.data?.title ? `설정 · ${project.data.title}` : '설정'}
      projectId={projectId}
    >
      <div className="tabbed">
        <nav className="tabs" aria-label="설정 구역">
          {groups.map((group, gi) => (
            <span className="tabs__group" key={group} role="group" aria-label={group}>
              {gi > 0 && <span className="tabs__sep" aria-hidden="true" />}
              {SECTIONS.filter((s) => s.group === group).map((s) => (
                <NavLink
                  key={s.key}
                  to={projectId !== undefined ? `/project/${projectId}/settings/${s.key}` : '/'}
                  className="tabs__item"
                  title={`${group} · ${s.label}`}
                  aria-current={section === s.key ? 'page' : undefined}
                >
                  {s.label}
                </NavLink>
              ))}
            </span>
          ))}
          <span className="tabs__group" role="group" aria-label="개인정보">
            <span className="tabs__sep" aria-hidden="true" />
            <NavLink
              to={projectId !== undefined ? `/project/${projectId}/settings/danger` : '/'}
              className="tabs__item tabs__item--danger"
              title="개인정보 · 내 녹음 지우기"
              aria-current={section === 'danger' ? 'page' : undefined}
            >
              내 녹음 지우기
            </NavLink>
          </span>
        </nav>
        <section className="pane">
          <div className="pane__body">
            {cannotLoad !== null && (
              <div className="sec">
                <Problem>{cannotLoad}</Problem>
                {projectId !== undefined && (
                  <div className="tf-row-actions" style={{ marginTop: 'var(--sp-3)' }}>
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      onClick={() => {
                        void project.refetch();
                        void membersQuery.refetch();
                      }}
                    >
                      다시 시도
                    </button>
                  </div>
                )}
              </div>
            )}
            {isLoading && (
              <div className="tf-loading-card" role="status">
                프로젝트 설정을 불러오는 중입니다…
              </div>
            )}
            {cannotLoad === null && !isLoading && section === 'role' && (
              <RoleSection key={projectId} mine={mine} save={m.saveRole} />
            )}
            {cannotLoad === null && !isLoading && section === 'profile' && (
              <ProfileSection key={projectId} save={m.saveProfile} />
            )}
            {cannotLoad === null && !isLoading && section === 'members' && (
              <MembersSection
                key={projectId}
                members={members}
                myRole={myRole}
                myUserId={me?.user_id}
                leave={m.leave}
                changeRole={m.changeRole}
                removeMember={m.removeMember}
              />
            )}
            {cannotLoad === null && !isLoading && section === 'general' && project.data && (
              <GeneralSection
                key={projectId}
                myRole={myRole}
                title={project.data.title}
                inviteCode={project.data.invite_code}
                startedAt={project.data.started_at}
                deadline={project.data.deadline}
                status={project.data.status}
                save={m.saveProject}
                rotate={m.rotateInvite}
                sendInvite={m.sendEmailInvite}
              />
            )}
            {cannotLoad === null && !isLoading && section === 'danger' && (
              <DangerSection key={projectId} revoke={m.revokeMyData} />
            )}
            {cannotLoad === null && !isLoading && (
              <Problem tone="incomplete">
                {unknownSectionNote(section, KNOWN_SECTIONS)}
              </Problem>
            )}
            {m.openMeeting.isError && (
              <Problem>{mutationError(m.openMeeting.error)}</Problem>
            )}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
