import { useEffect, useRef, useState, type ReactNode } from 'react';
import { MAIN_LANDMARK_ID, SKIP_HREF, SKIP_TEXT } from '@lib/nav/skip.ts';
import { Link, useLocation, useParams } from 'react-router-dom';
import { useProjects, useUnreadNotifications } from '../api/hooks.ts';
import { pageTitle } from '@lib/shell/title.ts';
import { appScreenOf, appSecondaryHref } from '@lib/nav/links.ts';
import { appRailHref, railAriaLabel, railIsWorthIt, railItems } from '@lib/nav/rail.ts';
import { badgeText } from '@lib/notifications/view.ts';
import { describeLogoutFailure, logoutOutcome } from '@lib/auth/session.ts';
import { api, ApiError } from '../api/client.ts';
import { Problem } from './Problem.tsx';
import { SettingsModal } from './SettingsModal.tsx';
import { triggerInstantCall } from '../lib/callStageStore.ts';
export { triggerInstantCall } from '../lib/callStageStore.ts';
import { CommandPalette } from './CommandPalette.tsx';

// 앱 셸 — 레일 72px + 헤더 56px + 판. R1: body 는 스크롤하지 않습니다.
// 레일은 홈 · 칸반 · 기여도 · 설정 + 빠른 런처(더보기) · 음성/성문 설정 · 로그아웃.

function IconHome() {
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" aria-hidden="true">
      <path d="M3.5 9.5 L10 3.5 L16.5 9.5 V16.5 H12 V12 H8 V16.5 H3.5 Z" strokeLinejoin="round" />
    </svg>
  );
}
function IconKanban() {
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" aria-hidden="true">
      <rect x="3" y="3.5" width="4" height="13" rx="1" />
      <rect x="8" y="3.5" width="4" height="9" rx="1" />
      <rect x="13" y="3.5" width="4" height="6" rx="1" />
    </svg>
  );
}
function IconTeam() {
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" aria-hidden="true">
      <circle cx="7.5" cy="7" r="2.6" />
      <path d="M3 16c0-2.5 2-4 4.5-4s4.5 1.5 4.5 4" strokeLinecap="round" />
      <circle cx="13.5" cy="7.5" r="2" />
      <path d="M13 12.2c2.1.3 3.7 1.6 3.7 3.8" strokeLinecap="round" />
    </svg>
  );
}
function IconLogout() {
  return (
    <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" aria-hidden="true">
      <path d="M12.5 6.5V4.5H3.5v11h9v-2" strokeLinejoin="round" />
      <path d="M8.5 10h8M14 7.5 16.5 10 14 12.5" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}

interface AppShellProps {
  title: string;
  /** 헤더 오른쪽 — 주 행동은 화면당 하나만. */
  actions?: ReactNode;
  /** 창 제목에만 쓸 이름. 안 주면 `title` 을 씁니다. */
  docTitle?: string;
  /** 제목 옆 모노 보조값 (건수·시각 등). */
  meta?: ReactNode;
  /** 회의 화면처럼 URL 에 projectId 가 없을 때 레일 목적지를 알려 줍니다. */
  projectId?: number;
  children: ReactNode;
}

const RAIL_BLOCKED_WHY = '프로젝트를 만들거나 초대 코드로 참가하면 열립니다';

export function AppShell({ title, docTitle, actions, meta, projectId, children }: AppShellProps) {
  const params = useParams();
  const { pathname } = useLocation();
  const { data: projects } = useProjects();
  const paramPid = params['projectId'] !== undefined ? Number(params['projectId']) : undefined;
  const rawPid = projectId ?? paramPid ?? projects?.[0]?.project_id;
  const pid = typeof rawPid === 'number' && Number.isInteger(rawPid) && rawPid > 0 ? rawPid : undefined;
  const { data: unread } = useUnreadNotifications(pid);
  const unreadCount = unread?.unread_count ?? 0;

  // Modals state
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<'voice' | 'account' | 'display'>('voice');
  const [cmdOpen, setCmdOpen] = useState(false);
  const cmdOpenerRef = useRef<HTMLElement | null>(null);
  const settingsOpenerRef = useRef<HTMLElement | null>(null);

  const openCommandPalette = () => {
    cmdOpenerRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setCmdOpen(true);
  };

  const openSettingsModal = (
    tab: 'voice' | 'account' | 'display',
    returnTo?: HTMLElement | null,
  ) => {
    settingsOpenerRef.current =
      returnTo !== undefined
        ? returnTo
        : document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
    setSettingsTab(tab);
    setSettingsOpen(true);
  };
  const effectiveDark = () => {
    const explicit = document.documentElement.dataset.theme;
    if (explicit === 'dark') return true;
    if (explicit === 'light') return false;
    return typeof window !== 'undefined' && window.matchMedia('(prefers-color-scheme: dark)').matches;
  };
  const [isDark, setIsDark] = useState(effectiveDark);
  const isMac =
    typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent);

  const toggleTheme = () => {
    const next = effectiveDark() ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try {
      window.localStorage.setItem('tf_theme', next);
    } catch {
      // ignore
    }
    setIsDark(next === 'dark');
  };
  useEffect(() => {
    const sync = () => setIsDark(effectiveDark());
    const observer = new MutationObserver(sync);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    mq.addEventListener?.('change', sync);
    return () => {
      observer.disconnect();
      mq.removeEventListener?.('change', sync);
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setCmdOpen((prev) => {
          if (!prev) {
            cmdOpenerRef.current =
              document.activeElement instanceof HTMLElement ? document.activeElement : null;
          }
          return !prev;
        });
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const projectRail = railIsWorthIt(projects ?? [])
    ? railItems(projects ?? [], appScreenOf(pathname), pid ?? null, appRailHref)
    : [];

  const noProject = pid === undefined;
  const isBoardGroup = pathname.includes('/kanban') || pathname.includes('/calendar');
  const isTeamGroup =
    pathname.includes('/contributions') ||
    pathname.includes('/reports') ||
    pathname.includes('/settings') ||
    pathname.includes('/notifications') ||
    pathname.includes('/activity') ||
    pathname.includes('/search');

  const items = [
    {
      label: '홈',
      screen: 'home' as const,
      active: pathname === '/' || pathname.startsWith('/meeting/'),
      icon: <IconHome />,
    },
    {
      label: '채팅',
      screen: 'chat' as const,
      active: pathname.includes('/chat'),
      icon: (
        <svg
          className="rail__icon"
          viewBox="0 0 18 18"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M2.5 3.5h13v8.5H6l-3.5 2.8V3.5z" />
        </svg>
      ),
    },
    {
      label: '칸반',
      screen: 'kanban' as const,
      active: isBoardGroup,
      icon: <IconKanban />,
    },
    {
      label: '팀',
      screen: 'contributions' as const,
      active: isTeamGroup,
      icon: <IconTeam />,
    },
  ].map((item) => ({
    ...item,
    to:
      pid === undefined
        ? '/'
        : item.screen === 'chat'
          ? appSecondaryHref('chat', pid)
          : appRailHref(item.screen as never, pid),
    blocked: noProject && item.screen !== 'home',
  }));

  const subNavItems =
    pid === undefined
      ? []
      : isBoardGroup
        ? [
            { label: '보드', to: appRailHref('kanban', pid), active: pathname.includes('/kanban') },
            { label: '일정', to: appSecondaryHref('calendar', pid), active: pathname.includes('/calendar') },
          ]
        : isTeamGroup
          ? [
              { label: '기여도', to: appRailHref('contributions', pid), active: pathname.includes('/contributions') },
              { label: '보고서', to: appSecondaryHref('reports', pid), active: pathname.includes('/reports') },
              { label: '활동', to: appSecondaryHref('activity', pid), active: pathname.includes('/activity') },
              { label: '설정', to: appRailHref('project', pid), active: pathname.includes('/settings') },
              {
                label: unreadCount > 0 ? `알림 (${badgeText(unreadCount)})` : '알림',
                to: appSecondaryHref('notifications', pid),
                active: pathname.includes('/notifications'),
              },
            ]
          : [];

  useEffect(() => {
    document.title = pageTitle(docTitle ?? title);
  }, [title, docTitle]);

  const [busy, setBusy] = useState(false);
  const [logoutProblem, setLogoutProblem] = useState<string | null>(null);
  const doLogout = async () => {
    setBusy(true);
    setLogoutProblem(null);
    let status: number | null = null;
    try {
      await api.post<void>('/api/auth/logout');
      status = 200;
    } catch (e) {
      status = e instanceof ApiError ? (e.status === 0 ? null : e.status) : null;
    }
    setBusy(false);
    if (logoutOutcome(status) === 'done') {
      window.location.href = '/app/login';
      return;
    }
    setLogoutProblem(describeLogoutFailure(status));
  };

  return (
    <div className="app">
      <a className="skip" href={SKIP_HREF}>
        {SKIP_TEXT}
      </a>
      <nav className="rail" aria-label="주 메뉴">
        <div className="rail__brand">TF</div>
        {projectRail.length > 0 && (
          <div className="prail" role="group" aria-label="프로젝트 바꾸기">
            {projectRail.map((item) => (
              <Link
                key={item.projectId}
                to={item.href}
                className="prail__item"
                aria-label={railAriaLabel(item)}
                title={item.label}
                aria-current={item.current ? 'true' : undefined}
              >
                <span aria-hidden="true">{item.initial}</span>
                {item.needsReview && <span className="prail__dot" aria-hidden="true" />}
              </Link>
            ))}
          </div>
        )}
        {items.map((item) =>
          item.blocked ? (
            <span
              key={item.label}
              className="rail__item rail__item--blocked"
              role="link"
              aria-disabled="true"
              tabIndex={0}
              aria-describedby="rail-blocked-why"
              title={RAIL_BLOCKED_WHY}
            >
              {item.icon}
              {item.label}
            </span>
          ) : (
            <Link
              key={item.label}
              to={item.to}
              className="rail__item"
              aria-current={item.active ? 'page' : undefined}
            >
              {item.icon}
              {item.label}
            </Link>
          ),
        )}
        <div className="rail__spacer" />

        {/* 데스크톱 레일 하단 보조 메뉴 (모바일은 4탭 엄지존 유지) */}
        <button
          type="button"
          className="rail__item rail__desktop-only"
          onClick={openCommandPalette}
          title={`빠른 실행 및 검색 (${isMac ? '⌘K' : 'Ctrl+K'})${unreadCount > 0 ? ` · 미확인 알림 ${unreadCount}건` : ''}`}
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" aria-hidden="true">
            <rect x="3" y="3" width="7" height="7" rx="1.5" />
            <rect x="14" y="3" width="7" height="7" rx="1.5" />
            <rect x="14" y="14" width="7" height="7" rx="1.5" />
            <rect x="3" y="14" width="7" height="7" rx="1.5" />
          </svg>
          검색
        </button>

        <button type="button" className="rail__item rail__logout rail__desktop-only" disabled={busy} onClick={() => void doLogout()}>
          <IconLogout />
          로그아웃
        </button>
        <p id="rail-blocked-why" className="visually-hidden">
          {RAIL_BLOCKED_WHY}
        </p>
      </nav>

      <main className="main" id={MAIN_LANDMARK_ID} tabIndex={-1}>
        <Problem>{logoutProblem}</Problem>
        <header className="appbar">
          <h1 className="appbar__title">{title}</h1>
          {meta !== undefined && <span className="appbar__meta">{meta}</span>}
          <div className="appbar__spacer" />

          {/* 깔끔하게 정돈된 상단 툴바: 통합 검색(Ctrl+K) + 음성 회의 + 알림 + 환경 설정 + 테마 */}
          <nav className="appbar__tools tf-toolbar" aria-label="빠른 도구">
            <button
              type="button"
              className="tf-search-pill"
              aria-label={`빠른 실행 및 검색 (${isMac ? '⌘K' : 'Ctrl+K'})`}
              onClick={openCommandPalette}
              title={`빠른 실행 및 메뉴 검색 (${isMac ? '⌘K' : 'Ctrl+K'})`}
            >
              <svg
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                aria-hidden="true"
              >
                <circle cx="11" cy="11" r="8" />
                <line x1="21" y1="21" x2="16.65" y2="16.65" />
              </svg>
              <span className="tf-search-pill__label">검색</span>
              <kbd className="dc-kbd">{isMac ? '⌘K' : 'Ctrl K'}</kbd>
            </button>

            <button
              type="button"
              className={`tf-call-pill${pid === undefined ? ' btn--unmet' : ''}`}
              aria-label="음성 회의"
              aria-disabled={pid === undefined}
              aria-describedby={pid === undefined ? 'rail-blocked-why' : undefined}
              onClick={() => {
                if (pid === undefined) return;
                triggerInstantCall(pid);
              }}
              title={
                pid === undefined
                  ? RAIL_BLOCKED_WHY
                  : '음성 회의실 열기 (개별 동의·통화·녹음)'
              }
            >
              <svg
                width="15"
                height="15"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                aria-hidden="true"
              >
                <polygon points="23 7 16 12 23 17 23 7" />
                <rect x="1" y="5" width="15" height="14" rx="2" />
              </svg>
              <span>음성 회의</span>
            </button>

            {pid !== undefined && (() => {
              const bellBadge = badgeText(unreadCount);
              const bellLabel = bellBadge !== null ? `알림 (미확인 ${bellBadge}건)` : '알림';
              return (
                <Link
                  to={appSecondaryHref('notifications', pid)}
                  className="tf-icon-pill tf-bell-btn"
                  aria-label={bellLabel}
                  title={bellLabel}
                >
                  <svg
                    width="15"
                    height="15"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    aria-hidden="true"
                  >
                    <path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9" />
                    <path d="M13.73 21a2 2 0 0 1-3.46 0" />
                  </svg>
                  <span>알림</span>
                  {bellBadge !== null && <span className="tf-bell-badge num">{bellBadge}</span>}
                </Link>
              );
            })()}

            <button
              type="button"
              className="tf-icon-pill"
              aria-label="환경 설정"
              onClick={() => openSettingsModal('voice')}
              title="환경 설정"
            >
              <svg
                width="15"
                height="15"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                aria-hidden="true"
              >
                <circle cx="12" cy="12" r="3" />
                <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z" />
              </svg>
              <span>환경 설정</span>
            </button>

            <button
              type="button"
              className="tf-icon-pill tf-icon-pill--square tf-theme-pill"
              onClick={toggleTheme}
              aria-label={isDark ? '라이트 모드로 전환' : '다크 모드로 전환'}
              title={isDark ? '라이트 모드로 전환' : '다크 모드로 전환'}
            >
              {isDark ? (
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                  <circle cx="12" cy="12" r="5" />
                  <path d="M12 1v2M12 21v2M4.22 4.22l1.42 1.42M18.36 18.36l1.42 1.42M1 12h2M21 12h2M4.22 19.78l1.42-1.42M18.36 5.64l1.42-1.42" />
                </svg>
              ) : (
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                  <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
                </svg>
              )}
            </button>
          </nav>

          {actions !== undefined && <span className="appbar__divider" aria-hidden="true" />}
          {actions}
        </header>
        {subNavItems.length > 0 && (
          <nav className="tf-subnav" aria-label="세부 메뉴">
            {subNavItems.map((sub) => (
              <Link
                key={sub.to}
                to={sub.to}
                className="tf-subnav__item"
                aria-current={sub.active ? 'page' : undefined}
              >
                {sub.label}
              </Link>
            ))}
          </nav>
        )}
        {children}
      </main>

      {/* 환경설정 모달 (CallStageModal 보다 뒤에 렌더링 + z-index: 250 으로 항상 최상단에 표시) */}
      <SettingsModal
        open={settingsOpen}
        initialTab={settingsTab}
        projectId={pid}
        returnFocusTo={settingsOpenerRef}
        onClose={() => setSettingsOpen(false)}
      />

      {/* Ctrl+K 빠른 명령 팔레트 */}
      <CommandPalette
        open={cmdOpen}
        projectId={pid}
        returnFocusTo={cmdOpenerRef}
        onClose={() => setCmdOpen(false)}
        onOpenCall={() => {
          triggerInstantCall(pid);
        }}
        onOpenSettings={(tab) => {
          openSettingsModal(tab, cmdOpenerRef.current);
        }}
      />
    </div>
  );
}
