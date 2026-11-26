import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, ApiError } from './client.ts';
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
import type { GithubHealth } from '@lib/github/health.ts';
import type { CalendarItem } from '@lib/calendar/month.ts';
import type { Task } from '@lib/kanban/board.ts';
import type { RosterEntry } from '@lib/lobby/room.ts';
import type { Analytics } from '@lib/analytics/view.ts';
import { canSearch, type Hit } from '@lib/search/view.ts';
import type { Notice } from '@lib/notifications/view.ts';
import type { ReportContent, ReportSummary } from '@lib/reports/view.ts';

/** 서버 `TaskBoardOut` 과 같은 모양. */
export interface TaskBoard {
  project_id: number;
  statuses: string[];
  tasks: Task[];
  former_assignees?: { user_id: number; name: string }[];
}
import type { TeamScore } from '@lib/contribution/view.ts';
import type { FinalRow, Payload } from '@lib/contribution/final.ts';
import type { Candidate, ReviewPayload } from '@lib/review/candidates.ts';
import type { TimelineUtterance } from '@lib/review/timeline.ts';
import type { Speaking } from '@lib/review/speaking.ts';
import type { UnresolvedIssue } from '@lib/review/minutes.ts';
import type { Finding } from '@lib/review/findings.ts';
import type { MeetingHighlight } from '@lib/review/highlights.ts';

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
    queryFn: async (): Promise<Me | null> => {
      try {
        return await api.get<Me>('/api/auth/me');
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) return null;
        throw e;
      }
    },
    staleTime: 60_000,
    retry: false,
  });
}

export function useProjects(enabled = true) {
  return useQuery({
    queryKey: ['projects'],
    queryFn: () => api.get<ProjectSummary[]>('/api/projects'),
    enabled,
  });
}

export function useMeetings(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'meetings'],
    queryFn: () => api.get<MeetingSummary[]>(`/api/projects/${projectId}/meetings`),
    enabled: projectId !== undefined,
  });
}

export function useMembers(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'members'],
    queryFn: () => api.get<Member[]>(`/api/projects/${projectId}/members`),
    enabled: projectId !== undefined,
  });
}

export function useContributions(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'contributions'],
    queryFn: () => api.get<TeamScore>(`/api/projects/${projectId}/contributions`),
    enabled: projectId !== undefined,
  });
}

export function useFinals(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'finals'],
    queryFn: () => api.get<FinalsOut>(`/api/projects/${projectId}/contributions/final`),
    enabled: projectId !== undefined,
  });
}

export function useAnalytics(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'analytics'],
    queryFn: () => api.get<Analytics>(`/api/projects/${projectId}/analytics`),
    enabled: projectId !== undefined,
  });
}

export function useUnreadNotifications(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'notifications', 'unread'],
    queryFn: async () => {
      const res = await api.get<{ unread?: number; unread_count?: number }>(
        `/api/projects/${projectId}/notifications/unread`,
      );
      const count = res.unread_count ?? res.unread ?? 0;
      return { unread_count: count, unread: count };
    },
    enabled: projectId !== undefined,
    refetchInterval: 15_000,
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
export function useMeetingProgress(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'progress'],
    queryFn: () => api.get<MeetingProgress>(`/api/meetings/${meetingId}/progress`),
    enabled: meetingId !== undefined,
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
    },
  });
}

/**
 * **아무것도 안 담긴 회의를 무릅니다** (결함 320).
 *
 * ⚠️ 레거시 로비에만 달고 여기를 비워 두면 결함 231 과 **똑같은 모양**이
 * 됩니다 — 그때는 반대 방향이었습니다(레거시에 있고 SPA 에 없었음).
 * 판단은 `@lib/lobby/room.ts` 의 `discardAffordance` 한 곳입니다.
 */
/**
 * **회의록을 만듭니다** (결함 306 → 321).
 *
 * ⚠️ 306 은 이 갈래를 부르는 곳이 **0곳**인 채로 보고서 화면이 「회의
 * 로비에서 회의록을 만드세요」라고 말하던 것을 잡았습니다. 그런데 그때
 * 고친 것은 **레거시 로비뿐**이었고, SPA 로비는 그대로 0곳이었습니다 —
 * `/app` 으로 들어온 사람에게는 여전히 갈 곳 없는 안내였습니다(결함 321).
 */
export function useMakeMinutes(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api.post<{ id: number; report_type: string }>(`/api/meetings/${meetingId}/minutes`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['reports'] });
    },
  });
}

export function useDiscardMeeting(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.del<void>(`/api/meetings/${meetingId}`),
    onSuccess: () => {
      /* ⚠️ **없앤 것을 다시 물으면 안 됩니다.** 처음에 이 회의의 질의를
         `invalidate` 했더니, 홈으로 옮겨 가기 전에 로비가 아직 붙어 있어서
         `GET /api/meetings/9`·`/consent`·`/tracks` 가 다시 나갔고 **404 가
         셋** 찍혔습니다(눌러 보고 네트워크를 읽어서 잡았습니다 — 화면에는
         아무 표시도 안 났습니다). 지운 것은 `remove` 입니다. */
      queryClient.removeQueries({ queryKey: ['meetings', meetingId] });
      // 목록은 살아 있으니 다시 셉니다 — 하나 줄었습니다.
      void queryClient.invalidateQueries({ queryKey: ['meetings'], exact: true });
      void queryClient.invalidateQueries({ queryKey: ['projects'] });
    },
  });
}

export function useProject(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'detail'],
    queryFn: () => api.get<ProjectDetail>(`/api/projects/${projectId}`),
    enabled: projectId !== undefined,
  });
}

export function useGithubHealth(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'github'],
    queryFn: () => api.get<GithubHealth>(`/api/projects/${projectId}/github`),
    enabled: projectId !== undefined,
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
      onSuccess: refreshMembers,
    }),
    saveGithubLogin: useMutation({
      mutationFn: (github_login: string) =>
        api.patch<Member>(`/api/projects/${projectId}/members/me/github`, { github_login }),
      onSuccess: () => {
        refreshMembers();
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'github'] });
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
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'github'] });
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'analytics'] });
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
    backfill: useMutation({
      mutationFn: () => api.post<unknown>(`/api/projects/${projectId}/github/backfill`, {}),
    }),
    leave: useMutation({
      mutationFn: () => api.post<void>(`/api/projects/${projectId}/members/me/leave`),
    }),
    /**
     * 팀원 등급 바꾸기 (`PROJECT-003`·`PROJECT-004`).
     *
     * ⚠️ 서버에는 처음부터 있었고 판단(`@lib/project/roles.ts`)도 있었는데
     *    **리디자인 SPA 만 안 부르고 있었습니다.** 레거시 화면이 부르고
     *    있어서 "아무도 안 쓰는 export" 가드도 통과했습니다 — 결함 197 과
     *    똑같은 모양입니다.
     */
    changeRole: useMutation({
      mutationFn: ({ userId, role }: { userId: number; role: string }) =>
        api.patch<Member>(`/api/projects/${projectId}/members/${userId}/role`, {
          project_role: role,
        }),
      onSuccess: refreshMembers,
    }),
    removeMember: useMutation({
      mutationFn: (userId: number) =>
        api.del<void>(`/api/projects/${projectId}/members/${userId}`),
      onSuccess: refreshMembers,
    }),
    revokeMyData: useMutation({
      mutationFn: () => api.post<RevokeResult>(`/api/projects/${projectId}/me/data`),
    }),
    openMeeting: useMutation({
      mutationFn: (title?: string) => {
        const trimmed = title?.trim();
        return api.post<{ meeting_id: number; project_id: number; status: string; consent_url: string }>(
          `/api/projects/${projectId}/meetings`,
          trimmed ? { title: trimmed } : {},
        );
      },
      onSuccess: () => {
        void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'meetings'] });
      },
    }),
  };
}

export function useMeeting(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId],
    queryFn: () => api.get<MeetingDetail>(`/api/meetings/${meetingId}`),
    enabled: meetingId !== undefined,
  });
}

export function useCandidates(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'candidates'],
    queryFn: () => api.get<Candidate[]>(`/api/meetings/${meetingId}/candidates`),
    enabled: meetingId !== undefined,
  });
}

export function useTimeline(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'timeline'],
    queryFn: () => api.get<TimelineResponse>(`/api/meetings/${meetingId}/timeline`),
    enabled: meetingId !== undefined,
  });
}

/**
 * 이 회의에서 무슨 말이 오갔나 (`REVIEW-005`) · 누가 얼마나 말했나
 * (`AI-AUDIO-005`) — **SPA 가 오래 안 부르던 둘** (결함 352).
 *
 * ⚠️ 서버는 **사람별 유형 건수를 안 줍니다.** 막는 자리를 화면이 아니라
 * API 에 둔 것이고(`docs/20` §3), 그래서 여기서도 받은 것을 그대로
 * `@lib` 에 넘깁니다 — 화면에서 다시 묶으면 그 순간 리더보드가 됩니다.
 */
export function useUtteranceTypes(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'utterance-types'],
    queryFn: () => api.get<TypeTally>(`/api/meetings/${meetingId}/utterance-types`),
    enabled: meetingId !== undefined,
  });
}

export function useSpeaking(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'speaking'],
    queryFn: () => api.get<Speaking>(`/api/meetings/${meetingId}/speaking`),
    enabled: meetingId !== undefined,
  });
}

export function useMeetingMembers(meetingId: number | undefined) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'members'],
    queryFn: () => api.get<Member[]>(`/api/meetings/${meetingId}/members`),
    enabled: meetingId !== undefined,
  });
}

export function useSubmitReview(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: ReviewPayload) =>
      api.post<ReviewResult>(`/api/meetings/${meetingId}/candidates/review`, payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId, 'candidates'] });
      /* ⛔ **회의도 다시 읽습니다** (결함 233). 확정하면 회의 상태가
         `confirmed` 로 바뀌는데, 안 읽으면 화면이 옛 상태를 들고
         「결정한 후보가 없습니다」라고 합니다 — 새로고침해야 「검토를
         마쳤습니다」가 나왔습니다. */
      void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId] });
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
    },
  });
}

export function useTasks(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'tasks'],
    queryFn: () => api.get<TaskBoard>(`/api/projects/${projectId}/tasks`),
    enabled: projectId !== undefined,
  });
}

export function useTaskMutations(projectId: number | undefined) {
  const queryClient = useQueryClient();
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'tasks'] });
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
      }) => api.post<Task>(`/api/projects/${projectId}/tasks`, payload),
      onSuccess: refresh,
    }),
    patchTask: useMutation({
      // ⚠️ 값이 문자열만은 아닙니다 — `priority` 는 숫자입니다 (`TASK-007`).
      //    `Record<string, string>` 로 두면 화면이 `String(priority)` 를
      //    보내게 되고, 서버는 `"0"` 을 받아 pydantic 이 강제 변환합니다.
      //    운 좋게 돌지만 계약이 거짓말을 하게 됩니다.
      mutationFn: ({
        taskId,
        patch,
      }: {
        taskId: number;
        patch: Record<string, string | number | number[] | null>;
      }) => api.patch<Task>(`/api/projects/${projectId}/tasks/${taskId}`, patch),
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
}

export function useConsent(meetingId: number | undefined, refetchMs?: number) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'consent'],
    queryFn: () => api.get<ConsentResponse>(`/api/meetings/${meetingId}/consent`),
    enabled: meetingId !== undefined,
    refetchInterval: refetchMs ?? false,
  });
}

export function useLobbyMutations(meetingId: number | undefined) {
  const queryClient = useQueryClient();
  const refresh = () => {
    /* ⚠️ **회의 자신도 무효로 만듭니다** (결함 440). 예전에는 `consent` 와
       `tracks` 만 다시 읽어서, 「강제 종료」로 서버가 `pending → queued` 로
       옮겨도 화면의 `meeting.data.status` 는 옛 값 그대로였습니다 — 15초를
       기다려도 「강제 종료」와 「녹음 화면으로」가 계속 눌렸고, 누르면
       `POST /tracks` 409 입니다. 새로고침해야 맞게 나왔습니다.

       ⚠️ 키는 **앞자리로 맞춥니다** — `['meetings', id]` 는 `consent`·
       `tracks`·`progress` 를 다 덮습니다. 셋을 따로 적으면 넷째가 생길 때
       또 빠집니다(이번이 정확히 그 모양입니다). */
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
      onSuccess: refresh,
    }),
    /* ⛔ **회의에 이름을 붙일 자리가 화면에 없었습니다** (결함 268).
       서버에는 길이 있었고 이미 연 회의도 제목만은 고치게 허용합니다 —
       부르는 화면이 0곳이었습니다. */
    rename: useMutation({
      mutationFn: (title: string) =>
        api.patch<unknown>(`/api/scheduled-meetings/${meetingId}`, { title }),
      onSuccess: () => {
        refresh();
        void queryClient.invalidateQueries({ queryKey: ['meetings', meetingId] });
        void queryClient.invalidateQueries({ queryKey: ['meetings'] });
      },
    }),
  };
}

export function useTracks(meetingId: number | undefined, refetchMs?: number) {
  return useQuery({
    queryKey: ['meetings', meetingId, 'tracks'],
    queryFn: () => api.get<TracksResponse>(`/api/meetings/${meetingId}/tracks`),
    enabled: meetingId !== undefined,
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
      }: {
        utteranceId: number;
        speakerId: number | null;
      }) =>
        api.patch<Utterance>(
          `/api/meetings/${meetingId}/utterances/${utteranceId}`,
          { speaker_id: speakerId },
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
      },
    }),
  };
}


export function useVoiceprint(projectId: number | undefined, enabled = true) {
  return useQuery({
    queryKey: ['projects', projectId, 'voiceprint'],
    queryFn: () => api.get<{ enrolled: boolean; has_stored_data: boolean; supported: boolean; dimension: number; message: string }>(`/api/projects/${projectId}/me/voiceprint`),
    enabled: projectId !== undefined && enabled,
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

export interface VoiceMatchResult {
  similarity: number;
  speaker_verdict: string;
  dimension: number;
}

export interface DemoCandidateTask {
  title: string;
  evidence_text: string;
}

export interface DemoAnalyzeResult {
  decisions: string[];
  tasks: DemoCandidateTask[];
  diarization_summary: string;
}

export function useDemoVoiceMatchMutation() {
  return useMutation({
    mutationFn: (payload: {
      sample_a: number[];
      sample_b: number[];
      speaker_names?: string[];
    }) => api.post<VoiceMatchResult>('/api/ai/demo/voice-match', payload),
  });
}

export function useDemoAnalyzeMutation() {
  return useMutation({
    mutationFn: (payload: {
      script: Array<{ speaker: string; text: string; start_sec: number; end_sec: number }>;
    }) => api.post<DemoAnalyzeResult>('/api/ai/demo/analyze', payload),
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
  const enabled = projectId !== undefined && canSearch(trimmed, null);
  return useQuery({
    queryKey: ['projects', projectId, 'search', trimmed],
    queryFn: () => {
      const qs = new URLSearchParams({ q: trimmed });
      return api.get<Hit[]>(`/api/projects/${projectId}/search?${qs.toString()}`);
    },
    enabled,
    staleTime: 15_000,
  });
}

export function useChatMessageSearch(projectId: number | undefined, query: string) {
  const trimmed = query.trim();
  const enabled = projectId !== undefined && canSearch(trimmed, null);
  return useQuery({
    queryKey: ['projects', projectId, 'messages', 'search', trimmed],
    queryFn: () => {
      const qs = new URLSearchParams({ q: trimmed });
      return api.get<ChatMessageSearchHit[]>(`/api/projects/${projectId}/messages/search?${qs.toString()}`);
    },
    enabled,
    staleTime: 15_000,
  });
}

export function useNotifications(projectId: number | undefined) {
  return useQuery({
    queryKey: ['projects', projectId, 'notifications', 'list'],
    queryFn: () => api.get<Notice[]>(`/api/projects/${projectId}/notifications`),
    enabled: projectId !== undefined,
  });
}

export function useMarkNotificationsRead(projectId: number | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: { notification_ids: number[]; all_unread: boolean }) =>
      api.post<{ marked: number }>(`/api/projects/${projectId}/notifications/read`, payload),
    onSuccess: () => {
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
    queryFn: () => api.get<ReportSummary[]>(`/api/projects/${projectId}/reports`),
    enabled: projectId !== undefined,
  });
}

export function useReportDetail(reportId: number | null | undefined) {
  return useQuery({
    queryKey: ['reports', reportId],
    queryFn: () => api.get<ReportDetail>(`/api/reports/${reportId}`),
    enabled: reportId !== null && reportId !== undefined,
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

export function useChatMutations(projectId: number | undefined) {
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
        api.post<{
          id: number;
          channel_id: number;
          author_id: number;
          author_name: string;
          body: string;
          reply_to_id: number | null;
          created_at: string;
          edited_at: string | null;
          deleted: boolean;
          mentions: string[];
          reactions: Array<{ mark: string; label: string; count: number }>;
          my_reaction: string | null;
        }>(`/api/channels/${channelId}/messages`, {
          body,
          reply_to_id: replyToId,
        }),
    }),
    editMessage: useMutation({
      mutationFn: ({ messageId, body }: { messageId: number; body: string }) =>
        api.patch<{
          id: number;
          channel_id: number;
          author_id: number;
          author_name: string;
          body: string;
          reply_to_id: number | null;
          created_at: string;
          edited_at: string | null;
          deleted: boolean;
          mentions: string[];
          reactions: Array<{ mark: string; label: string; count: number }>;
          my_reaction: string | null;
        }>(`/api/messages/${messageId}`, { body }),
    }),
    deleteMessage: useMutation({
      mutationFn: (messageId: number) => api.del<void>(`/api/messages/${messageId}`),
    }),
    setReaction: useMutation({
      mutationFn: ({ messageId, mark }: { messageId: number; mark: string }) =>
        api.put<unknown>(`/api/messages/${messageId}/reaction`, { mark }),
    }),
    removeReaction: useMutation({
      mutationFn: (messageId: number) => api.del<void>(`/api/messages/${messageId}/reaction`),
    }),
    createChannel: useMutation({
      mutationFn: (payload: { name: string; kind: string }) =>
        api.post<{ id: number; kind: string; name: string; position: number }>(
          `/api/projects/${projectId}/channels`,
          payload,
        ),
    }),
    renameChannel: useMutation({
      mutationFn: ({ channelId, name }: { channelId: number; name: string }) =>
        api.patch<unknown>(`/api/channels/${channelId}`, { name }),
    }),
    archiveChannel: useMutation({
      mutationFn: (channelId: number) => api.del<void>(`/api/channels/${channelId}`),
    }),
    reorderChannels: useMutation({
      mutationFn: (channelIds: number[]) =>
        api.put<unknown>(`/api/projects/${projectId}/channels/order`, {
          channel_ids: channelIds,
        }),
    }),
    startVoiceMeeting: useMutation({
      mutationFn: (title: string) =>
        api.post<{ id: number; meeting_id?: number }>('/api/meetings', {
          project_id: projectId,
          title,
        }),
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
    queryFn: () => {
      const qs = new URLSearchParams({ since, until });
      return api.get<CalendarItem[]>(`/api/projects/${projectId}/calendar?${qs.toString()}`);
    },
    enabled: projectId !== undefined,
  });
}

export function useScheduleMutations(projectId: number | undefined) {
  const queryClient = useQueryClient();
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'calendar'] });
    void queryClient.invalidateQueries({ queryKey: ['projects', projectId, 'meetings'] });
  };
  return {
    schedule: useMutation({
      mutationFn: (payload: { title: string; at: string }) =>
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

export function useActivity(projectId: number | undefined, limit = 100) {
  return useQuery({
    queryKey: ['projects', projectId, 'activity', limit],
    queryFn: () =>
      api.get<ActivityEntry[]>(`/api/projects/${projectId}/activity?limit=${limit}`),
    enabled: projectId !== undefined,
  });
}

export function useFilteredProjectSearch(
  projectId: number | undefined,
  params: { q: string; assignee: string; status: string } | null,
) {
  const enabled =
    projectId !== undefined &&
    params !== null &&
    canSearch(params.q, { assignee: params.assignee, status: params.status });
  return useQuery({
    queryKey: ['projects', projectId, 'search-page', params],
    queryFn: () => {
      const qs = new URLSearchParams();
      if (params!.q.trim() !== '') qs.set('q', params!.q.trim());
      if (params!.assignee !== '') qs.set('assignee_id', params!.assignee);
      if (params!.status !== '') qs.set('status', params!.status);
      return api.get<Hit[]>(`/api/projects/${projectId}/search?${qs.toString()}`);
    },
    enabled,
    staleTime: 15_000,
  });
}


