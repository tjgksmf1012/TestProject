import { Link } from 'react-router-dom';
import type { PreMeetingBrief } from '../api/hooks.ts';

interface PreMeetingBriefCardProps {
  projectId: number;
  brief: PreMeetingBrief | undefined;
  defaultOpen?: boolean;
  compact?: boolean;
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
}: PreMeetingBriefCardProps) {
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
                  <Link
                    key={`task-${tid}`}
                    className="chip chip--evidence"
                    to={`/project/${projectId}/kanban?task=${tid}`}
                  >
                    업무 #{tid}
                  </Link>
                ))}
                {(b.meeting_ids ?? []).slice(0, 3).map((mid) => (
                  <Link
                    key={`meeting-${mid}`}
                    className="chip chip--evidence"
                    to={`/meeting/${mid}/review`}
                  >
                    회의 #{mid}
                  </Link>
                ))}
              </div>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}
