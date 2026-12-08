import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, ApiError } from './client.ts';
import { shouldRetryQuery } from '@lib/ui/load.ts';
import type {
  Me,
  MeetingSummary,
  Member,
  ProjectDetail,
  ProjectSummary,
  RevokeResult,
  Utterance,
  TracksResponse,
  TypeTally,
} from './types.ts';
import type { CalendarItem } from '@lib/calendar/month.ts';
import type { ChatChannel, ChatMessage, ReactionChoice } from '@lib/chat/view.ts';
import type { Task } from '@lib/kanban/board.ts';
import type { RosterEntry } from '@lib/lobby/room.ts';
import type { Analytics } from '@lib/analytics/view.ts';
import { canSearch, type Hit } from '@lib/search/view.ts';
import type { Notice } from '@lib/notifications/view.ts';
import type { ReportContent, ReportSummary } from '@lib/reports/view.ts';
import type { TeamScore } from '@lib/contribution/view.ts';
import type { FinalRow, Payload } from '@lib/contribution/final.ts';
import type { Candidate, ReviewPayload } from '@lib/review/candidates.ts';
import type { TimelineUtterance } from '@lib/review/timeline.ts';
import type { Speaking } from '@lib/review/speaking.ts';
import type { UnresolvedIssue } from '@lib/review/minutes.ts';
import type { Finding } from '@lib/review/findings.ts';
import type { MeetingHighlight } from '@lib/review/highlights.ts';

function positiveId(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value > 0;
}

/** 서버 `TaskBoardOut` 과 같은 모양. */
export interface TaskBoard {
  project_id: number;
  statuses: string[];
  tasks: Task[];
  former_assignees?: { user_id: number; name: string }[];
}

export interface ChannelKindChoice {
  kind: string;
  label: string;
  hint?: string;
}

/** 서버 `MeetingDetail` 과 같은 모양. */
export interface MeetingDetail {
  id: number;
  project_id: number;
  title: string | null;
  status: string;
  /** 잡아만 둔 회의는 `null` (결함 287). */
  started_at: string | null;
  /** 잡아 둔 시각. 이미 연 회의는 `null`. */
  scheduled_at: string | null;
  capture_mode: string;
  summary: string | null;
  next_agenda: string[];
  unresolved_issues: UnresolvedIssue[];
  findings: Finding[];
  highlights?: MeetingHighlight[];
}

/** 서버 `TimelineOut` 과 같은 모양. */
export interface TimelineResponse {
  utterances: TimelineUtterance[];
  has_audio: boolean;
}

/** 서버 `ReviewResult` 와 같은 모양. */
export interface ReviewResult {
  approved_task_ids: number[];
  approved_count: number;
  failures: Record<number, string[]>;
}

/** 서버 `FinalsOut` 과 같은 모양. */
export interface FinalsOut {
  run_id: number;
  finals: FinalRow[];
  notice: string;
}

// 로그인 여부는 401 로 판별합니다 — 401 은 오류가 아니라 "로그인 전" 상태입니다.
export function useMe() {
  return useQuery({
    queryKey: ['me'],
    queryFn: async ({ signal }): Promise<Me | null> => {
      try {
        return await api.get<Me>('/api/auth/me', signal);
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) return null;
        throw e;
      }
    },
    staleTime: 60_000,
    retry: (failureCount, error) =>
      shouldRetryQuery(error instanceof ApiError ? error.status : null, failureCount),
  });
}

export function useProjects(enabled = true) {
  return useQuery({
    queryKey: ['projects'],
    queryFn: ({ signal }) => api.get<ProjectSummary[]>('/api/projects', signal),
    staleTime: 60_000,
    enabled,
  });
}

export function useMeetings(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'meetings'],
    queryFn: ({ signal }) => api.get<MeetingSummary[]>(`/api/projects/${projectId}/meetings`, signal),
    enabled: positiveId(projectId),
  });
}

export function useMembers(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'members'],
    queryFn: ({ signal }) => api.get<Member[]>(`/api/projects/${projectId}/members`, signal),
    staleTime: 60_000,
    enabled: positiveId(projectId),
  });
}

export function useContributions(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'contributions'],
    queryFn: ({ signal }) => api.get<TeamScore>(`/api/projects/${projectId}/contributions`, signal),
    enabled: positiveId(projectId),
  });
}

export function useFinals(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'finals'],
    queryFn: ({ signal }) =>
      api.get<FinalsOut>(`/api/projects/${projectId}/contributions/final`, signal),
    enabled: positiveId(projectId),
  });
}

export function useAnalytics(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'analytics'],
    queryFn: ({ signal }) => api.get<Analytics>(`/api/projects/${projectId}/analytics`, signal),
    enabled: positiveId(projectId),
  });
}

export function useUnreadNotifications(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'notifications', 'unread'],
    queryFn: async ({ signal }) => {
      const res = await api.get<{ unread?: number; unread_count?: number }>(
        `/api/projects/${projectId}/notifications/unread`,
        signal,
      );
      const count = res.unread_count ?? res.unread ?? 0;
      return { unread_count: count, unread: count };
    },
    enabled: positiveId(projectId),
    refetchInterval: 30_000,
  });
}

export function useChannels(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'channels'],
    queryFn: ({ signal }) => api.get<ChatChannel[]>(`/api/projects/${projectId}/channels`, signal),
    enabled: positiveId(projectId),
  });
}

export function useChatReactions() {
  return useQuery({
    queryKey: ['chat', 'reactions'],
    queryFn: ({ signal }) => api.get<ReactionChoice[]>('/api/chat/reactions', signal),
    staleTime: Infinity,
  });
}

export function useChannelKinds() {
  return useQuery({
    queryKey: ['chat', 'channel-kinds'],
    queryFn: ({ signal }) => api.get<ChannelKindChoice[]>('/api/chat/channel-kinds', signal),
    staleTime: Infinity,
  });
}

export function useChatMentions(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'mentions'],
    queryFn: ({ signal }) =>
      api.get<{ mention_total: number }>(`/api/projects/${projectId}/mentions`, signal),
    enabled: positiveId(projectId),
    refetchInterval: 30_000,
  });
}

/**
 * 프로젝트 만들기 · 초대 코드로 참가 (결함 426).
 *
 * ⚠️ **왜 여기 있나** — 이 둘은 화면(`Home.tsx`)에서 `api.post(...)` 를
 * **직접** 부르고 있었습니다. 그러면 `main.tsx` 의 `mutationCache.onError`
 * (`endSessionIfOver`)를 **안 거칩니다.** 세션이 죽은 채 「만들기」를
 * 누르면 401 이 나고 대화상자가 「로그인이 필요합니다」라고 말하는데,
 * 그 대화상자에 로그인으로 가는 자리는 **없습니다** — 결함 227 이 고친
 * 바로 그 병이 `useMutation` 을 안 거치는 자리에서 살아 있었습니다.
 *
 * 실패를 **한 자리에서** 받는다는 결정(`main.tsx` 머리말)은 그 한 자리를
 * 지나갈 때만 참입니다.
 */
export function useCreateProject() {
  return useMutation({
    mutationFn: (title: string) =>
      api.post<{ project_id: number }>('/api/projects', { title }),
  });
}

export function useJoinProject() {
  return useMutation({
    mutationFn: (inviteCode: string) =>
      api.post<{ project_id: number }>('/api/projects/join', { invite_code: inviteCode }),
  });
}

export function useConfirmFinals(projectId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (finals: Payload[]) =>
      api.post<FinalsOut>(`/api/projects/${projectId}/contributions/final`, { finals }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'finals'] });
    },
  });
}

/** 서버 `ProgressOut` 과 같은 모양. */
export interface MeetingProgress {
  stage: string | null;
  percent: number | null;
  detail: string;
  /** 화면에 그대로 쓸 한 줄. 서버와 화면이 **같은 문장**을 씁니다. */
  message: string;
  /**
   * 지금 다시 처리할 수 있는가 (결함 114).
   *
   * ⚠️ **판단은 서버가 합니다.** 화면이 `status` 를 보고 스스로 정하면
   * "언제 다시 처리할 수 있는가" 규칙이 두 곳에 생깁니다.
   */
  can_reprocess: boolean;
}

/**
 * 회의 처리 진행 상황.
 *
 * ⛔ SPA 로비는 이걸 **한 번도 안 물어봤습니다** (결함 231). 그래서
 * `can_reprocess` 가 화면에 닿지 않았고, 처리에 실패한 회의가
 * 「아래 트랙이 온전한지 확인하세요」 라고만 하고 **누를 것을 안 줬습니다.**
 */
export function useMeetingProgress(
  meetingId: number | undefined,
  refetchMs?: number,
  enabled = true,
) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'progress'],
    queryFn: ({ signal }) => api.get<MeetingProgress>(`/api/meetings/${meetingId}/progress`, signal),
    enabled: enabled && positiveId(meetingId),
    refetchInterval: refetchMs ?? false,
  });
}

/** 실패했거나 큐에 걸린 회의를 다시 처리합니다 (결함 114 · 231). */
export function useReprocess(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api.post<{ meeting_id: number; status: string; message: string }>(
        `/api/meetings/${meetingId}/reprocess`,
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId] });
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId, 'progress'] });
      void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      void queryClient.invalidateQueries({ predicate: (q) => q.queryKey[2] === 'meetings' });
    },
  });
}

/**
 * **회의록을 만듭니다** (결함 306 → 321).
 */
export function useMakeMinutes(meetingId: number | undefined, projectId?: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api.post<{ id: number; report_type: string }>(`/api/meetings/${meetingId}/minutes`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['reports'] });
      if (positiveId(projectId)) {
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'reports'] });
      } else {
        void queryClient.invalidateQueries({
          predicate: (q) => q.queryKey[2] === 'reports',
        });
      }
    },
  });
}

export function useDiscardMeeting(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.del<void>(`/api/meetings/${meetingId}`),
    onSuccess: () => {
      queryClient.removeQueries({ queryKey: ['meetings', meetingId] });
      void queryClient.invalidateQueries({ queryKey: ['meetings'], exact: true });
      void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      void queryClient.invalidateQueries({
        predicate: (q) => q.queryKey[2] === 'meetings' || q.queryKey[2] === 'calendar',
      });
    },
  });
}

export function useProject(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'detail'],
    queryFn: ({ signal }) => api.get<ProjectDetail>(`/api/projects/${projectId}`, signal),
    enabled: positiveId(projectId),
  });
}

/** 설정 화면의 저장들 — 성공하면 관련 조회를 새로 고칩니다. */
export function useSettingsMutations(projectId: number | undefined) {
  const queryClient = useQueryClient();
  const refreshMembers = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'members'] });
  };
  const refreshProject = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'detail'] });
  };
  return {
    saveRole: useMutation({
      mutationFn: (role_shares: Record<string, number>) =>
        api.patch<Member>(`/api/projects/${projectId}/members/me`, { role_shares }),
      onSuccess: () => {
        refreshMembers();
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'contributions'] });
      },
    }),
    saveProfile: useMutation({
      mutationFn: (payload: {
        bio?: string;
        avatar?: string;
        name?: string;
        current_password?: string;
        new_password?: string;
      }) => api.patch<Me>('/api/auth/me/profile', payload),
      onSuccess: () => {
        void queryClient.invalidateQueries({ queryKey: ['me'] });
        refreshMembers();
      },
    }),
    saveProject: useMutation({
      mutationFn: (payload: {
        title?: string;
        github_repo?: string;
        started_at?: string | null;
        deadline?: string | null;
        status?: string;
      }) => api.patch<ProjectDetail>(`/api/projects/${projectId}`, payload),
      onSuccess: () => {
        refreshProject();
        void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'analytics'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'calendar'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'voiceprint'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'pre-meeting-brief'] });
      },
    }),
    rotateInvite: useMutation({
      mutationFn: () => api.post<ProjectDetail>(`/api/projects/${projectId}/invite/rotate`),
      onSuccess: refreshProject,
    }),
    sendEmailInvite: useMutation({
      mutationFn: (email: string) =>
        api.post<{ sent: boolean; message: string }>(
          `/api/projects/${projectId}/invite/email`,
          { email },
        ),
    }),
    leave: useMutation({
      mutationFn: () => api.post<void>(`/api/projects/${projectId}/members/me/leave`),
      onSuccess: () => {
        queryClient.removeQueries({ queryKey: ['projects', projectId] });
        void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      },
    }),
    changeRole: useMutation({
      mutationFn: ({ userId, role }: { userId: number; role: string }) =>
        api.patch<Member>(`/api/projects/${projectId}/members/${userId}/role`, {
          project_role: role,
        }),
      onSuccess: () => {
        refreshMembers();
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'contributions'] });
      },
    }),
    removeMember: useMutation({
      mutationFn: (userId: number) =>
        api.del<void>(`/api/projects/${projectId}/members/${userId}`),
      onSuccess: () => {
        refreshMembers();
        refreshProject();
        void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'analytics'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'contributions'] });
      },
    }),
    revokeMyData: useMutation({
      mutationFn: () => api.post<RevokeResult>(`/api/projects/${projectId}/me/data`),
      onSuccess: () => {
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'voiceprint'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'contributions'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'activity'] });
      },
    }),
    openMeeting: useMutation({
      mutationFn: (
        input?: string | { title?: string; captureMode?: 'multitrack' | 'single' },
      ) => {
        const rawTitle = typeof input === 'string' ? input : input?.title;
        const captureMode = typeof input === 'string' ? undefined : input?.captureMode;
        const trimmed = rawTitle?.trim();
        const body: Record<string, string> = {};
        if (trimmed) body.title = trimmed;
        if (captureMode) body.capture_mode = captureMode;
        return api.post<{ meeting_id: number; project_id: number; status: string; consent_url: string }>(
          `/api/projects/${projectId}/meetings`,
          body,
        );
      },
      onSuccess: () => {
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'meetings'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'calendar'] });
        void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      },
    }),
  };
}

export function useMeeting(meetingId: number | undefined, refetchMs?: number) {
  return useQuery({
    queryKey: ['meetings', meetingId],
    queryFn: ({ signal }) => api.get<MeetingDetail>(`/api/meetings/${meetingId}`, signal),
    enabled: positiveId(meetingId),
    refetchInterval: refetchMs ?? false,
  });
}

export function useCandidates(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'candidates'],
    queryFn: ({ signal }) => api.get<Candidate[]>(`/api/meetings/${meetingId}/candidates`, signal),
    enabled: positiveId(meetingId),
  });
}

export function useTimeline(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'timeline'],
    queryFn: ({ signal }) => api.get<TimelineResponse>(`/api/meetings/${meetingId}/timeline`, signal),
    enabled: positiveId(meetingId),
  });
}

export function useUtteranceTypes(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'utterance-types'],
    queryFn: ({ signal }) => api.get<TypeTally>(`/api/meetings/${meetingId}/utterance-types`, signal),
    enabled: positiveId(meetingId),
  });
}

export interface SemanticInefficiencySignal {
  kind: string;
  kind_ko: string;
  severity: string;
  score: number;
  method: 'semantic' | 'rule' | string;
  utterance_ids: number[];
  detail: string;
}

export interface SemanticInefficiencyResult {
  meeting_id: number;
  engine: string;
  signal_count: number;
  signals: SemanticInefficiencySignal[];
  latency_ms: number;
}

export function useMeetingSemanticInefficiencies(
  meetingId: number | undefined,
  enabled = true,
) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'inefficiencies', 'semantic'],
    queryFn: ({ signal }) =>
      api.get<SemanticInefficiencyResult>(
        `/api/meetings/${meetingId}/inefficiencies/semantic`,
        signal,
      ),
    enabled: enabled && positiveId(meetingId),
    staleTime: 120_000,
    retry: false,
  });
}

export function useSpeaking(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'speaking'],
    queryFn: ({ signal }) => api.get<Speaking>(`/api/meetings/${meetingId}/speaking`, signal),
    enabled: positiveId(meetingId),
  });
}

export function useMeetingMembers(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'members'],
    queryFn: ({ signal }) => api.get<Member[]>(`/api/meetings/${meetingId}/members`, signal),
    enabled: positiveId(meetingId),
  });
}

export function useSubmitReview(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: ReviewPayload) =>
      api.post<ReviewResult>(`/api/meetings/${meetingId}/candidates/review`, payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId, 'candidates'] });
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId] });
      void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      void queryClient.invalidateQueries({
        predicate: (q) =>
          q.queryKey[2] === 'tasks' ||
          q.queryKey[2] === 'meetings' ||
          q.queryKey[2] === 'contributions' ||
          q.queryKey[2] === 'analytics' ||
          q.queryKey[2] === 'pre-meeting-brief',
      });
    },
  });
}

export function useCreateCandidate(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: {
      title: string;
      source_utterance_id: number;
      assignee_id?: number | null;
      deadline?: string | null;
    }) => api.post<Candidate>(`/api/meetings/${meetingId}/candidates`, payload),
    onSuccess: (created) => {
      queryClient.setQueryData<Candidate[]>(['meetings', meetingId, 'candidates'], (old) =>
        old ? (old.some((c) => c.id === created.id) ? old : [...old, created]) : [created],
      );
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId, 'candidates'] });
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId] });
      void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      void queryClient.invalidateQueries({ predicate: (q) => q.queryKey[2] === 'meetings' });
    },
  });
}

export function useTasks(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'tasks'],
    queryFn: ({ signal }) => api.get<TaskBoard>(`/api/projects/${projectId}/tasks`, signal),
    enabled: positiveId(projectId),
  });
}

export function useTaskMutations(projectId: number | undefined) {
  const queryClient = useQueryClient();
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'tasks'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'analytics'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'contributions'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'calendar'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'notifications'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'pre-meeting-brief'] });
    void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
  };
  return {
    createTask: useMutation({
      mutationFn: (payload: {
        title: string;
        status?: string;
        priority?: number;
        start_date?: string | null;
        deadline?: string | null;
        assignee_ids?: number[];
        blocked_by?: number[];
      }) => api.post<Task>(`/api/projects/${projectId}/tasks`, payload),
      onSuccess: refresh,
    }),
    patchTask: useMutation({
      mutationFn: ({
        taskId,
        patch,
      }: {
        taskId: number;
        patch: Record<string, string | number | number[] | null>;
      }) => api.patch<Task>(`/api/projects/${projectId}/tasks/${taskId}`, patch),
      onMutate: async ({ taskId, patch }) => {
        if (!positiveId(projectId)) return { prev: undefined as TaskBoard | undefined };
        const key = ['projects', projectId, 'tasks'] as const;
        await queryClient.cancelQueries({ queryKey: key });
        const prev = queryClient.getQueryData<TaskBoard>(key);
        if (prev) {
          queryClient.setQueryData<TaskBoard>(key, {
            ...prev,
            tasks: prev.tasks.map((t) =>
              t.id === taskId
                ? {
                    ...t,
                    ...(typeof patch.status === 'string' ? { status: patch.status } : {}),
                    ...(typeof patch.title === 'string' ? { title: patch.title } : {}),
                    ...(typeof patch.priority === 'number' ? { priority: patch.priority } : {}),
                    ...('deadline' in patch
                      ? { deadline: (patch.deadline as string | null) ?? null }
                      : {}),
                    ...('start_date' in patch
                      ? { start_date: (patch.start_date as string | null) ?? null }
                      : {}),
                  }
                : t,
            ),
          });
        }
        return { prev };
      },
      onError: (_err, _vars, ctx) => {
        if (ctx?.prev && positiveId(projectId)) {
          queryClient.setQueryData(['projects', projectId, 'tasks'], ctx.prev);
        }
      },
      onSuccess: refresh,
    }),
    setAssignees: useMutation({
      mutationFn: ({ taskId, userIds }: { taskId: number; userIds: number[] }) =>
        api.put<Task>(`/api/projects/${projectId}/tasks/${taskId}/assignees`, {
          user_ids: userIds,
        }),
      onSuccess: refresh,
    }),
    deleteTask: useMutation({
      mutationFn: (taskId: number) =>
        api.del<void>(`/api/projects/${projectId}/tasks/${taskId}`),
      onSuccess: refresh,
    }),
  };
}

/** 서버 `ConsentOut` 과 같은 모양. */
export interface ConsentResponse {
  meeting_id: number;
  roster: RosterEntry[];
  all_confirmed: boolean;
  message: string;
  capture_mode?: string;
}

export function useConsent(meetingId: number | undefined, refetchMs?: number) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'consent'],
    queryFn: ({ signal }) => api.get<ConsentResponse>(`/api/meetings/${meetingId}/consent`, signal),
    enabled: positiveId(meetingId),
    refetchInterval: refetchMs ?? false,
  });
}

export function useLobbyMutations(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId] });
  };
  return {
    consent: useMutation({
      mutationFn: (payload: { consent_type: string; consented: boolean }) =>
        api.post<ConsentResponse>(`/api/meetings/${meetingId}/consent`, payload),
      onSuccess: refresh,
    }),
    finish: useMutation({
      mutationFn: () => api.post<unknown>(`/api/meetings/${meetingId}/finish`),
      onSuccess: () => {
        refresh();
        void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
        void queryClient.invalidateQueries({ predicate: (q) => q.queryKey[2] === 'meetings' });
      },
    }),
    rename: useMutation({
      mutationFn: (title: string) =>
        api.patch<unknown>(`/api/scheduled-meetings/${meetingId}`, { title }),
      onSuccess: () => {
        refresh();
        void queryClient.invalidateQueries({ queryKey: ['meetings'], exact: true });
        void queryClient.invalidateQueries({
          predicate: (q) => q.queryKey[2] === 'meetings' || q.queryKey[2] === 'calendar',
        });
      },
    }),
  };
}

export function useTracks(meetingId: number | undefined, refetchMs?: number) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'tracks'],
    queryFn: ({ signal }) => api.get<TracksResponse>(`/api/meetings/${meetingId}/tracks`, signal),
    enabled: positiveId(meetingId),
    refetchInterval: refetchMs ?? false,
  });
}

export function useUtteranceMutations(meetingId: number) {
  const queryClient = useQueryClient();
  return {
    reassignSpeaker: useMutation({
      mutationFn: ({
        utteranceId,
        speakerId,
        applyToLabel,
      }: {
        utteranceId: number;
        speakerId: number | null;
        applyToLabel?: boolean;
      }) =>
        api.patch<Utterance>(
          `/api/meetings/${meetingId}/utterances/${utteranceId}`,
          applyToLabel ? { speaker_id: speakerId, apply_to_label: true } : { speaker_id: speakerId },
        ),
      onSuccess: () => {
        void queryClient.invalidateQueries({
          queryKey: ['meetings', meetingId, 'timeline'],
        });
        void queryClient.invalidateQueries({
          queryKey: ['meetings', meetingId, 'utterances'],
        });
        void queryClient.invalidateQueries({
          queryKey: ['meetings', meetingId, 'utterance-types'],
        });
        void queryClient.invalidateQueries({
          queryKey: ['meetings', meetingId, 'speaking'],
        });
        void queryClient.invalidateQueries({
          predicate: (q) => q.queryKey[2] === 'contributions',
        });
      },
    }),
  };
}


export function useVoiceprint(projectId: number | undefined, enabled = true) {
  return useQuery({
    queryKey: ['projects', projectId, 'voiceprint'],
    queryFn: ({ signal }) =>
      api.get<{
        enrolled: boolean;
        has_stored_data: boolean;
        supported: boolean;
        dimension: number;
        message: string;
      }>(`/api/projects/${projectId}/me/voiceprint`, signal),
    enabled: positiveId(projectId) && enabled,
  });
}

export function useDeleteVoiceprint(projectId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.del<void>(`/api/projects/${projectId}/me/voiceprint`),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'voiceprint'] }); },
  });
}

export function useAccountSecurityMutations() {
  return {
    updatePassword: useMutation({
      mutationFn: (payload: { current_password: string; new_password: string }) =>
        api.patch<Me>('/api/auth/me/profile', payload),
    }),
  };
}

export function useLogout() {
  return useMutation({
    mutationFn: () => api.post<void>('/api/auth/logout'),
  });
}

export interface SemanticQaCitation {
  utterance_id: number;
  meeting_id: number | null;
  meeting_title: string;
  speaker: string;
  start_sec: number;
  text: string;
  similarity: number;
}

export interface SemanticQaResult {
  question: string;
  grounded: boolean;
  answer: string;
  citations: SemanticQaCitation[];
  embedding_engine: string;
  llm_engine: string;
  latency_ms: number;
}

export interface PreMeetingBriefBullet {
  category: 'overdue' | 'unresolved' | 'agenda' | 'upcoming' | string;
  label: string;
  detail: string;
  task_ids?: number[];
  meeting_ids?: number[];
}

export interface PreMeetingBrief {
  project_name: string;
  headline: string;
  bullets: PreMeetingBriefBullet[];
  counts: {
    overdue_tasks: number;
    unresolved_issues: number;
    next_agenda: number;
    upcoming_tasks: number;
  };
  engine: string;
  latency_ms: number;
}

export interface ChatTaskDraftResult {
  suggested_title: string;
  suggested_due_date: string | null;
  suggested_assignee_hint: string | null;
  suggested_assignee_id: number | null;
  similar_existing_tasks: Array<{
    task_id: number | null;
    title: string;
    status: string;
    similarity: number;
  }>;
  has_duplicate_warning: boolean;
  embedding_engine: string;
  latency_ms: number;
}

export function useSemanticQaMutation(projectId: number | undefined) {
  return useMutation({
    mutationFn: (payload: { question: string; top_k?: number; signal?: AbortSignal }) =>
      api.post<SemanticQaResult>(
        `/api/projects/${projectId}/search/qa`,
        { question: payload.question, ...(payload.top_k ? { top_k: payload.top_k } : {}) },
        payload.signal,
      ),
  });
}

export function usePreMeetingBrief(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'pre-meeting-brief'],
    queryFn: ({ signal }) =>
      api.get<PreMeetingBrief>(`/api/projects/${projectId}/pre-meeting-brief`, signal),
    enabled: positiveId(projectId),
    staleTime: 60_000,
  });
}

export function useChatToTaskDraftMutation(projectId: number | undefined) {
  return useMutation({
    mutationFn: (payload: { message_text: string }) =>
      api.post<ChatTaskDraftResult>(`/api/projects/${projectId}/chat-to-task/draft`, payload),
  });
}

export interface ChatMessageSearchHit {
  channel_id: number;
  channel_name: string;
  message: {
    id: number;
    channel_id: number;
    author_id: number;
    author_name: string;
    body: string;
    created_at: string;
  };
}

export function useProjectSearch(projectId: number | undefined, query: string) {
  const trimmed = query.trim();
  const enabled = positiveId(projectId) && canSearch(trimmed, null);
  return useQuery({
    queryKey: ['projects', projectId, 'search', trimmed],
    queryFn: ({ signal }) => {
      const qs = new URLSearchParams({ q: trimmed });
      return api.get<Hit[]>(`/api/projects/${projectId}/search?${qs.toString()}`, signal);
    },
    enabled,
    staleTime: 15_000,
  });
}

export function useChatMessageSearch(projectId: number | undefined, query: string) {
  const trimmed = query.trim();
  const enabled = positiveId(projectId) && canSearch(trimmed, null);
  return useQuery({
    queryKey: ['projects', projectId, 'messages', 'search', trimmed],
    queryFn: ({ signal }) => {
      const qs = new URLSearchParams({ q: trimmed });
      return api.get<ChatMessageSearchHit[]>(
        `/api/projects/${projectId}/messages/search?${qs.toString()}`,
        signal,
      );
    },
    enabled,
    staleTime: 15_000,
  });
}

export function useNotifications(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'notifications', 'list'],
    queryFn: ({ signal }) => api.get<Notice[]>(`/api/projects/${projectId}/notifications`, signal),
    enabled: positiveId(projectId),
  });
}

export function useMarkNotificationsRead(projectId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: { notification_ids: number[]; all_unread: boolean }) =>
      api.post<{ marked: number }>(`/api/projects/${projectId}/notifications/read`, payload),
    onMutate: async (variables) => {
      await queryClient.cancelQueries({ queryKey: ['projects', projectId, 'notifications'] });
      const prevList = queryClient.getQueryData<Notice[]>([
        'projects',
        projectId,
        'notifications',
        'list',
      ]);
      const prevUnread = queryClient.getQueryData<{ unread_count: number; unread?: number }>([
        'projects',
        projectId,
        'notifications',
        'unread',
      ]);
      if (variables.all_unread) {
        queryClient.setQueryData(['projects', projectId, 'notifications', 'unread'], {
          unread_count: 0,
          unread: 0,
        });
        queryClient.setQueryData<Notice[]>(
          ['projects', projectId, 'notifications', 'list'],
          (old) => old?.map((n) => (n.notification_id !== null ? { ...n, read: true } : n)),
        );
      } else {
        const ids = new Set(variables.notification_ids);
        const delta = prevList
          ? prevList.filter((n) => n.notification_id !== null && ids.has(n.notification_id) && !n.read).length
          : variables.notification_ids.length;
        queryClient.setQueryData<{ unread_count: number; unread?: number }>(
          ['projects', projectId, 'notifications', 'unread'],
          (old) => {
            const next = Math.max(0, (old?.unread_count ?? 0) - delta);
            return { unread_count: next, unread: next };
          },
        );
        queryClient.setQueryData<Notice[]>(
          ['projects', projectId, 'notifications', 'list'],
          (old) =>
            old?.map((n) =>
              n.notification_id !== null && ids.has(n.notification_id) ? { ...n, read: true } : n,
            ),
        );
      }
      return { prevList, prevUnread };
    },
    onError: (_err, _vars, ctx) => {
      if (ctx?.prevList !== undefined) {
        queryClient.setQueryData(['projects', projectId, 'notifications', 'list'], ctx.prevList);
      }
      if (ctx?.prevUnread !== undefined) {
        queryClient.setQueryData(['projects', projectId, 'notifications', 'unread'], ctx.prevUnread);
      }
    },
    onSuccess: (_res, variables) => {
      // onMutate 에서 이미 낙관적 차감을 수행했으므로 여기서는 이중 차감하지 않고 서버 값으로 동기화한다 (FE-008).
      if (variables.all_unread) {
        queryClient.setQueryData(['projects', projectId, 'notifications', 'unread'], {
          unread_count: 0,
          unread: 0,
        });
        queryClient.setQueryData<Notice[]>(
          ['projects', projectId, 'notifications', 'list'],
          (old) => old?.map((n) => (n.notification_id !== null ? { ...n, read: true } : n)),
        );
      } else {
        const ids = new Set(variables.notification_ids);
        queryClient.setQueryData<Notice[]>(
          ['projects', projectId, 'notifications', 'list'],
          (old) =>
            old?.map((n) =>
              n.notification_id !== null && ids.has(n.notification_id) ? { ...n, read: true } : n,
            ),
        );
      }
      void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'notifications'] });
    },
  });
}

export interface ReportDetail {
  id: number;
  report_type: string;
  meeting_id: number | null;
  period_start: string | null;
  period_end: string | null;
  generated_at: string;
  content: ReportContent;
}

export function useReports(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'reports'],
    queryFn: ({ signal }) => api.get<ReportSummary[]>(`/api/projects/${projectId}/reports`, signal),
    enabled: positiveId(projectId),
  });
}

export function useReportDetail(reportId: number | null | undefined) {
  return useQuery({
    queryKey: ['reports', reportId],
    queryFn: ({ signal }) => api.get<ReportDetail>(`/api/reports/${reportId}`, signal),
    enabled: positiveId(reportId),
  });
}

export function useGenerateReport(projectId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (report_type: 'weekly' | 'final') =>
      api.post<ReportDetail>(`/api/projects/${projectId}/reports`, { report_type }),
    onSuccess: (created) => {
      queryClient.setQueryData(['reports', created.id], created);
      void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'reports'] });
    },
  });
}

export function useGenerateMeetingMinutes(projectId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (meetingId: number) =>
      api.post<ReportDetail>(`/api/meetings/${meetingId}/minutes`),
    onSuccess: (created) => {
      queryClient.setQueryData(['reports', created.id], created);
      void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'reports'] });
    },
  });
}

export function useChatMutations(projectId: number | undefined) {
  const queryClient = useQueryClient();
  const refreshChannels = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'channels'] });
  };
  return {
    sendMessage: useMutation({
      mutationFn: ({
        channelId,
        body,
        replyToId,
      }: {
        channelId: number;
        body: string;
        replyToId: number | null;
      }) =>
        api.post<ChatMessage>(`/api/channels/${channelId}/messages`, {
          body,
          reply_to_id: replyToId,
        }),
    }),
    uploadAttachment: useMutation({
      mutationFn: ({
        channelId,
        file,
        body,
        replyToId,
      }: {
        channelId: number;
        file: File;
        body?: string;
        replyToId?: number | null;
      }) => {
        const headers: Record<string, string> = {
          'Content-Type': file.type || 'application/octet-stream',
          'X-File-Name': encodeURIComponent(file.name),
        };
        if (body && body.trim() !== '') {
          headers['X-Message-Body'] = encodeURIComponent(body.trim());
        }
        if (replyToId !== null && replyToId !== undefined) {
          headers['X-Reply-To-Id'] = String(replyToId);
        }
        return api.upload<ChatMessage>(`/api/channels/${channelId}/attachments`, file, headers);
      },
    }),
    editMessage: useMutation({
      mutationFn: ({ messageId, body }: { messageId: number; body: string }) =>
        api.patch<ChatMessage>(`/api/messages/${messageId}`, { body }),
    }),
    deleteMessage: useMutation({
      mutationFn: (messageId: number) => api.del<ChatMessage>(`/api/messages/${messageId}`),
    }),
    setReaction: useMutation({
      mutationFn: ({ messageId, mark }: { messageId: number; mark: string | null }) =>
        api.put<ChatMessage>(`/api/messages/${messageId}/reaction`, { mark }),
    }),
    createChannel: useMutation({
      mutationFn: (payload: { name: string; kind: string }) =>
        api.post<ChatChannel>(`/api/projects/${projectId}/channels`, payload),
      onSuccess: refreshChannels,
    }),
    renameChannel: useMutation({
      mutationFn: ({ channelId, name }: { channelId: number; name: string }) =>
        api.patch<ChatChannel>(`/api/channels/${channelId}`, { name }),
      onSuccess: refreshChannels,
    }),
    archiveChannel: useMutation({
      mutationFn: (channelId: number) => api.del<void>(`/api/channels/${channelId}`),
      onSuccess: refreshChannels,
    }),
    reorderChannels: useMutation({
      mutationFn: (channelIds: number[]) =>
        api.put<ChatChannel[]>(`/api/projects/${projectId}/channels/order`, {
          channel_ids: channelIds,
        }),
      onSuccess: refreshChannels,
    }),
    startVoiceMeeting: useMutation({
      mutationFn: ({ title, channelId }: { title: string; channelId: number }) =>
        api.post<{ meeting_id: number; project_id: number; status: string; consent_url: string }>(
          `/api/projects/${projectId}/meetings`,
          { title, channel_id: channelId },
        ),
      onSuccess: () => {
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'meetings'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'calendar'] });
        void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
      },
    }),
  };
}

export interface ActivityEntry {
  id: number;
  at: string;
  action: string;
  label: string;
  who: string | null;
  target: string;
  target_label: string;
  touches_contribution: boolean;
}

export function useCalendar(
  projectId: number | undefined,
  since: string,
  until: string,
) {
  return useQuery({
    queryKey: ['projects', projectId, 'calendar', since, until],
    queryFn: ({ signal }) => {
      const qs = new URLSearchParams({ since, until });
      return api.get<CalendarItem[]>(`/api/projects/${projectId}/calendar?${qs.toString()}`, signal);
    },
    enabled: positiveId(projectId),
    placeholderData: keepPreviousData,
  });
}

export function useScheduleMutations(projectId: number | undefined) {
  const queryClient = useQueryClient();
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'calendar'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'meetings'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'pre-meeting-brief'] });
    void queryClient.invalidateQueries({ queryKey: ['projects'], exact: true });
  };
  return {
    schedule: useMutation({
      mutationFn: (payload: { title: string; at: string; channel_id?: number | null }) =>
        api.post<unknown>(`/api/projects/${projectId}/scheduled-meetings`, payload),
      onSuccess: refresh,
    }),
    reschedule: useMutation({
      mutationFn: ({ meetingId, title, at }: { meetingId: number; title: string; at: string }) =>
        api.patch<unknown>(`/api/scheduled-meetings/${meetingId}`, { title, at }),
      onSuccess: refresh,
    }),
    cancel: useMutation({
      mutationFn: (meetingId: number) =>
        api.del<void>(`/api/scheduled-meetings/${meetingId}`),
      onSuccess: refresh,
    }),
  };
}

export function useActivity(projectId: number | undefined, limit = 100, beforeId?: number) {
  return useQuery({
    queryKey: ['projects', projectId, 'activity', limit, beforeId ?? null],
    queryFn: ({ signal }) => {
      const qs = new URLSearchParams({ limit: String(limit) });
      if (positiveId(beforeId)) qs.set('before_id', String(beforeId));
      return api.get<ActivityEntry[]>(`/api/projects/${projectId}/activity?${qs.toString()}`, signal);
    },
    enabled: positiveId(projectId),
  });
}

export function useFilteredProjectSearch(
  projectId: number | undefined,
  params: { q: string; assignee: string; status: string } | null,
) {
  const enabled =
    positiveId(projectId) &&
    params !== null &&
    canSearch(params.q, { assignee: params.assignee, status: params.status });
  return useQuery({
    queryKey: ['projects', projectId, 'search-page', params],
    queryFn: ({ signal }) => {
      const qs = new URLSearchParams();
      if (params!.q.trim() !== '') qs.set('q', params!.q.trim());
      if (params!.assignee !== '') qs.set('assignee_id', params!.assignee);
      if (params!.status !== '') qs.set('status', params!.status);
      return api.get<Hit[]>(`/api/projects/${projectId}/search?${qs.toString()}`, signal);
    },
    enabled,
    staleTime: 15_000,
  });
}


