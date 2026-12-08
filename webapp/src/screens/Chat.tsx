import { useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useProjects } from '../api/hooks.ts';
import { AppShell } from '../components/AppShell.tsx';
import { ChatWorkspace } from '../components/ChatWorkspace.tsx';
import { Problem } from '../components/Problem.tsx';
import { channelTitle, type ChatChannel } from '@lib/chat/view.ts';
import { describeLoadFailure } from '@lib/ui/load.ts';
import { statusOf } from '../api/client.ts';

export default function Chat() {
  const navigate = useNavigate();
  const { projectId } = useParams<{ projectId: string }>();
  const rawPid = Number(projectId);
  const pid = Number.isInteger(rawPid) && rawPid > 0 ? rawPid : undefined;
  const [searchParams, setSearchParams] = useSearchParams();
  const rawCh = Number(searchParams.get('channel') ?? '0');
  const requestedChannelParam = Number.isInteger(rawCh) && rawCh > 0 ? rawCh : 0;

  const projectsQuery = useProjects();
  const [activeChannel, setActiveChannel] = useState<ChatChannel | null>(null);
  const [showCreateChannel, setShowCreateChannel] = useState(false);
  const [showSearch, setShowSearch] = useState(false);

  return (
    <AppShell
      projectId={pid}
      title={activeChannel ? `채팅 · ${channelTitle(activeChannel)}` : '채팅'}
      meta={
        <span className="meta-chips">
          <span className="meta-chip">실시간 팀 채널</span>
        </span>
      }
      actions={
        pid !== undefined && !projectsQuery.isError ? (
          <div className="tf-row-actions">
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              aria-expanded={showSearch}
              onClick={() => setShowSearch((v) => !v)}
            >
              {showSearch ? '검색 닫기' : '대화 찾기'}
            </button>
            <button
              type="button"
              className="btn btn--primary btn--sm"
              aria-expanded={showCreateChannel}
              onClick={() => setShowCreateChannel((v) => !v)}
            >
              {showCreateChannel ? '채널 추가 닫기' : '+ 채널 만들기'}
            </button>
          </div>
        ) : undefined
      }
    >
      {projectsQuery.isError && (
        <Problem>
          <span>{describeLoadFailure('프로젝트 목록', statusOf(projectsQuery.error))}</span>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => void projectsQuery.refetch()}
          >
            다시 시도
          </button>
        </Problem>
      )}

      {pid === undefined ? (
        <div className="panes">
          <section className="pane">
            <div className="pane__body">
              <div className="empty">프로젝트를 찾을 수 없습니다. 주소가 맞는지 확인해 주세요.</div>
            </div>
          </section>
        </div>
      ) : (
        <ChatWorkspace
          projectId={pid}
          initialChannelId={requestedChannelParam}
          showCreateChannel={showCreateChannel}
          onShowCreateChannelChange={setShowCreateChannel}
          showSearch={showSearch}
          onShowSearchChange={setShowSearch}
          onActiveChannelChange={setActiveChannel}
          onChannelUrlSync={(channelId) => {
            const next = new URLSearchParams(searchParams);
            if (channelId === null) next.delete('channel');
            else next.set('channel', String(channelId));
            setSearchParams(next, { replace: true });
          }}
          onNavigate={(to) => navigate(to)}
        />
      )}
    </AppShell>
  );
}
