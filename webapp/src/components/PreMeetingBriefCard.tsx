import { Link, useInRouterContext } from 'react-router-dom';
import type { PreMeetingBrief } from '../api/hooks.ts';

interface PreMeetingBriefCardProps {
  projectId: number;
  brief: PreMeetingBrief | undefined;
  defaultOpen?: boolean;
  compact?: boolean;
  onNavigate?: (to: string) => void;
}

function BriefNavChip({
  to,
  label,
  inRouter,
  onNavigate,
}: {
  to: string;
  label: string;
  inRouter: boolean;
  onNavigate?: (to: string) => void;
}) {
  if (inRouter) {
    return (
      <Link className="chip chip--evidence" to={to}>
        {label}
      </Link>
    );
  }
  return (
    <a
      className="chip chip--evidence"
      href={`/app${to}`}
      onClick={(e) => {
        if (!onNavigate || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
          return;
        }
        e.preventDefault();
        onNavigate(to);
      }}
    >
      {label}
    </a>
  );
}

/**
 * 회의 전 30초 AI 브리핑 공용 카드 (`FE-001`, `UX-003`).
 * Home · Calendar · Lobby · CallStageModal 에서 단일 컴포넌트를 공유합니다.
 */
export function PreMeetingBriefCard({
  projectId,
  brief,
  defaultOpen = false,
  compact = false,
  onNavigate,
}: PreMeetingBriefCardProps) {
  const inRouter = useInRouterContext();
  if (!brief || brief.bullets.length === 0) return null;

  return (
    <details
      className={`ai-brief-card${compact ? ' ai-brief-card--compact' : ''}`}
      open={defaultOpen || undefined}
    >
      <summary className="ai-brief-card__summary">
        <span className="ai-brief-card__badge">30초 브리핑</span>
        <span className="ai-brief-card__headline">{brief.headline}</span>
        <span className="ai-brief-card__chevron" aria-hidden="true">
          ▾
        </span>
      </summary>
      <ul className="ai-brief-card__list">
        {brief.bullets.map((b, i) => (
          <li key={`${b.category}-${i}`} className="ai-brief-card__item">
            <div className="ai-brief-card__item-body">
              <strong className="ai-brief-card__label">{b.label}</strong>
              <span className="ai-brief-card__detail">{b.detail}</span>
            </div>
            {((b.task_ids && b.task_ids.length > 0) ||
              (b.meeting_ids && b.meeting_ids.length > 0)) && (
              <div className="ai-brief-card__links">
                {(b.task_ids ?? []).slice(0, 4).map((tid) => (
                  <BriefNavChip
                    key={`task-${tid}`}
                    to={`/project/${projectId}/kanban?task=${tid}`}
                    label={`업무 #${tid}`}
                    inRouter={inRouter}
                    onNavigate={onNavigate}
                  />
                ))}
                {(b.meeting_ids ?? []).slice(0, 3).map((mid) => (
                  <BriefNavChip
                    key={`meeting-${mid}`}
                    to={`/meeting/${mid}/review`}
                    label={`회의 #${mid}`}
                    inRouter={inRouter}
                    onNavigate={onNavigate}
                  />
                ))}
              </div>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}
