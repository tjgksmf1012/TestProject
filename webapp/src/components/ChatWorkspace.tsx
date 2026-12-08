import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
  type ClipboardEvent,
  type MouseEvent,
} from 'react';
import { api, detailOf, statusOf } from '../api/client.ts';
import {
  useChannelKinds,
  useChannels,
  useChatMentions,
  useChatMutations,
  useChatReactions,
  useChatToTaskDraftMutation,
  useMe,
  useMembers,
  useTaskMutations,
  type ChatMessageSearchHit,
  type ChatTaskDraftResult,
} from '../api/hooks.ts';
import * as DropdownMenu from '@radix-ui/react-dropdown-menu';
import { DatePicker } from './DatePicker.tsx';
import { Picker } from './Picker.tsx';
import { Problem } from './Problem.tsx';
import { confirmAction } from './ConfirmDialog.tsx';
import {
  attachmentDownloadUrl,
  attachmentProblem,
  formatFileSize,
  isImageAttachment,
  MAX_FILE_BYTES,
  MAX_IMAGE_BYTES,
} from '@lib/chat/attachments.ts';
import {
  canEdit,
  canSend,
  carriesMessages,
  channelTitle,
  continuesRun,
  dayGroups,
  DELETED_TEXT,
  describeEmptyChannel,
  describeTime,
  EDITED_MARK,
  hasOlderMessages,
  MAX_BODY,
  mentionSegments,
  MESSAGE_PAGE,
  offerableReactions,
  olderCursor,
  prependOlder,
  quoteFor,
  reactionAriaLabel,
  reactionIcon,
  scrollIntentFor,
  sendBlockedReason,
  streamClosedNote,
  voiceChannelNote,
  type ChatChannel,
  type ChatMessage,
} from '@lib/chat/view.ts';
import { describeStatus } from '@lib/kanban/board.ts';
import { PRIORITY_DEFAULT } from '@lib/kanban/priority.ts';
import { labelInList } from '@lib/people/labels.ts';
import { blockedReason, canSearch, excerpt } from '@lib/search/view.ts';
import { describeActionFailure, describeLoadFailure, isImeComposing } from '@lib/ui/load.ts';

interface StreamFrame {
  kind?: string;
  message?: ChatMessage;
}

/** FE-006: 서버 메시지(id > 0)는 id 오름차순, 낙관적 임시 메시지(id <= 0)는 생성순으로 맨 뒤에 유지합니다. */
function sortChatMessages(list: readonly ChatMessage[]): ChatMessage[] {
  return [...list].sort((a, b) => {
    const aTemp = a.id <= 0;
    const bTemp = b.id <= 0;
    if (aTemp !== bTemp) return aTemp ? 1 : -1;
    if (aTemp && bTemp) return b.id - a.id;
    return a.id - b.id;
  });
}

const FALLBACK_CHANNEL_KINDS = [
  { kind: 'text', label: '텍스트 채널', hint: '메시지와 파일·이미지를 주고받습니다.' },
  { kind: 'voice', label: '음성 채널', hint: '회의실과 연결해 실시간 통화·녹음을 엽니다.' },
];

function ReactionGlyph({ mark }: { mark: string }) {
  const kind = reactionIcon(mark);
  if (kind === 'check') {
    return (
      <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <path
          d="M3.2 8.3l3.1 3.1 6.5-6.6"
          stroke="currentColor"
          strokeWidth="1.7"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (kind === 'thumb') {
    return (
      <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <path
          d="M5.5 7.2V13H3.3V7.2h2.2zm1.1 5.8h4.6c.6 0 1.1-.4 1.2-1l.8-4c.1-.7-.4-1.3-1.1-1.3H9.2l.4-2.3c.1-.5-.2-1-.7-1.1l-.6-.1L5.8 7v6h.8z"
          stroke="currentColor"
          strokeWidth="1.3"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (kind === 'ask') {
    return (
      <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <circle cx="8" cy="8" r="6" stroke="currentColor" strokeWidth="1.4" />
        <path
          d="M6.5 6.3a1.6 1.6 0 1 1 2.2 1.5c-.5.2-.7.5-.7 1v.3"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
        />
        <circle cx="8" cy="11.3" r="0.75" fill="currentColor" />
      </svg>
    );
  }
  if (kind === 'heart') {
    return (
      <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <path
          d="M8 13.2s-5-3.1-5-6.6A2.7 2.7 0 0 1 8 5.1a2.7 2.7 0 0 1 5 1.5c0 3.5-5 6.6-5 6.6z"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  return null;
}

export interface ChatWorkspaceProps {
  projectId: number;
  embedded?: boolean;
  initialChannelId?: number;
  showCreateChannel?: boolean;
  onShowCreateChannelChange?: (open: boolean) => void;
  showSearch?: boolean;
  onShowSearchChange?: (open: boolean) => void;
  onActiveChannelChange?: (channel: ChatChannel | null) => void;
  onChannelUrlSync?: (channelId: number | null) => void;
  onNavigate?: (to: string) => void;
}

export function ChatWorkspace({
  projectId,
  embedded = false,
  initialChannelId = 0,
  showCreateChannel: controlledCreate,
  onShowCreateChannelChange,
  showSearch: controlledSearch,
  onShowSearchChange,
  onActiveChannelChange,
  onChannelUrlSync,
  onNavigate,
}: ChatWorkspaceProps) {
  const go = useCallback(
    (to: string) => {
      if (onNavigate) onNavigate(to);
      else window.location.assign(`/app${to}`);
    },
    [onNavigate],
  );
  const handleLinkClick = useCallback(
    (event: MouseEvent<HTMLAnchorElement>, to: string) => {
      if (!onNavigate || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      onNavigate(to);
    },
    [onNavigate],
  );

  const { data: me } = useMe();
  const meId = me?.user_id ?? null;
  const membersQuery = useMembers(projectId);
  const members = useMemo(() => membersQuery.data ?? [], [membersQuery.data]);
  const channelsQuery = useChannels(projectId);
  const reactionsQuery = useChatReactions();
  const kindsQuery = useChannelKinds();
  const mentionsQuery = useChatMentions(projectId);
  const chatMutations = useChatMutations(projectId);
  const taskMutations = useTaskMutations(projectId);

  const [channels, setChannels] = useState<ChatChannel[]>([]);
  const [mobileChannelsOpen, setMobileChannelsOpen] = useState(false);
  const [openId, setOpenId] = useState<number | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [hasOlder, setHasOlder] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [streamWarning, setStreamWarning] = useState<string | null>(null);
  const [wsConnected, setWsConnected] = useState(false);
  const [wsNonce, setWsNonce] = useState(0);

  // 작성·첨부·답글·수정·멘션 상태
  const [draft, setDraft] = useState('');
  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [dragOverStream, setDragOverStream] = useState(false);
  const [sending, setSending] = useState(false);
  const [replyTarget, setReplyTarget] = useState<ChatMessage | null>(null);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState('');
  const [openReactionPickerFor, setOpenReactionPickerFor] = useState<number | null>(null);
  const [showMentionBar, setShowMentionBar] = useState(false);
  const [mentionDismissed, setMentionDismissed] = useState(false);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [cursorPos, setCursorPos] = useState(0);

  // 채팅 → 칸반 업무 변환 인라인 폼 상태
  const [promotingMsg, setPromotingMsg] = useState<ChatMessage | null>(null);
  const [promoteTitle, setPromoteTitle] = useState('');
  const [promoteStatus, setPromoteStatus] = useState<'todo' | 'in_progress'>('todo');
  const [promoteDeadline, setPromoteDeadline] = useState('');
  const [promoteAssignees, setPromoteAssignees] = useState<number[]>([]);
  const [promoting, setPromoting] = useState(false);
  const [promotedLinks, setPromotedLinks] = useState<Record<number, { id: number; title: string }>>({});
  const [promoteDraftHint, setPromoteDraftHint] = useState<ChatTaskDraftResult | null>(null);
  const [promoteDraftLoading, setPromoteDraftLoading] = useState(false);
  const [promoteDraftError, setPromoteDraftError] = useState<string | null>(null);
  const draftTaskMutation = useChatToTaskDraftMutation(projectId);

  // 채널 추가 / 이름 수정 상태
  const [localCreate, setLocalCreate] = useState(false);
  const showCreateChannel = controlledCreate ?? localCreate;
  const setShowCreateChannel = useCallback(
    (next: boolean | ((prev: boolean) => boolean)) => {
      const value = typeof next === 'function' ? next(showCreateChannel) : next;
      if (onShowCreateChannelChange) onShowCreateChannelChange(value);
      else setLocalCreate(value);
    },
    [onShowCreateChannelChange, showCreateChannel],
  );
  const [newChannelName, setNewChannelName] = useState('');
  const [newChannelKind, setNewChannelKind] = useState('text');
  const [creatingChannel, setCreatingChannel] = useState(false);
  const [renamingChannelId, setRenamingChannelId] = useState<number | null>(null);
  const [renameChannelDraft, setRenameChannelDraft] = useState('');

  // 대화 검색 상태
  const [localSearch, setLocalSearch] = useState(false);
  const showSearch = controlledSearch ?? localSearch;
  const setShowSearch = useCallback(
    (next: boolean | ((prev: boolean) => boolean)) => {
      const value = typeof next === 'function' ? next(showSearch) : next;
      if (onShowSearchChange) onShowSearchChange(value);
      else setLocalSearch(value);
    },
    [onShowSearchChange, showSearch],
  );
  const [searchQuery, setSearchQuery] = useState('');
  const [submittedSearchQuery, setSubmittedSearchQuery] = useState('');
  const [searchHits, setSearchHits] = useState<ChatMessageSearchHit[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [creatingVoiceMeeting, setCreatingVoiceMeeting] = useState(false);

  const sendReasonId = useId();
  const searchReasonId = useId();
  const createChannelReasonId = useId();

  const streamBoxRef = useRef<HTMLDivElement | null>(null);
  const composerRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const renameInputRef = useRef<HTMLInputElement | null>(null);
  const editTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const promoteInputRef = useRef<HTMLInputElement | null>(null);
  const newChannelInputRef = useRef<HTMLInputElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const prevMessagesRef = useRef<readonly ChatMessage[]>([]);
  const pendingScrollRestoreRef = useRef<{ scrollHeight: number; scrollTop: number } | null>(null);
  const initialSelectedRef = useRef<number | null>(null);
  const loadSeqRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);
  const activeChannelIdRef = useRef<number | null>(null);
  const reactionBusyRef = useRef<Set<number>>(new Set());
  const tempIdRef = useRef(0);
  const textSendBusyRef = useRef(false);
  const promoteDraftSeqRef = useRef(0);
  const promoteDirtyRef = useRef({ title: false, due: false, assignees: false });

  useEffect(() => () => loadAbortRef.current?.abort(), []);

  // A11Y-005: 반응 선택기 바깥 영역 클릭 시 자동 닫기
  useEffect(() => {
    if (openReactionPickerFor === null) return;
    const onPointerDown = (ev: globalThis.MouseEvent) => {
      const target = ev.target as HTMLElement | null;
      if (target?.closest('.tf-chat-reaction-picker-wrap') != null) return;
      setOpenReactionPickerFor(null);
    };
    document.addEventListener('mousedown', onPointerDown);
    return () => document.removeEventListener('mousedown', onPointerDown);
  }, [openReactionPickerFor]);

  const visibleMessageCount = useMemo(
    () => messages.filter((m) => !m.deleted).length,
    [messages],
  );

  const reactionChoices = useMemo(() => reactionsQuery.data ?? [], [reactionsQuery.data]);
  const channelKinds = useMemo(
    () => (kindsQuery.data && kindsQuery.data.length > 0 ? kindsQuery.data : FALLBACK_CHANNEL_KINDS),
    [kindsQuery.data],
  );
  const mentionTotal = mentionsQuery.data?.mention_total ?? 0;

  // 프로젝트가 바뀌면 이전 프로젝트의 모든 일시 상태를 초기화합니다.
  useEffect(() => {
    setChannels([]);
    setOpenId(null);
    setMessages([]);
    setHasOlder(false);
    setDraft('');
    setPendingFile(null);
    setReplyTarget(null);
    setEditingId(null);
    setEditDraft('');
    setPromotingMsg(null);
    setOpenReactionPickerFor(null);
    setRenamingChannelId(null);
    setSearchQuery('');
    setSubmittedSearchQuery('');
    setSearchHits(null);
    setProblem(null);
    setStreamWarning(null);
    initialSelectedRef.current = null;
  }, [projectId]);

  useEffect(() => {
    if (!channelsQuery.data) return;
    const chList = channelsQuery.data;
    setChannels(chList);
    setOpenId((prev) => {
      if (prev !== null && chList.some((c) => c.id === prev)) return prev;
      const preferred =
        (initialChannelId > 0 ? chList.find((c) => c.id === initialChannelId) : undefined) ??
        chList.find((c) => carriesMessages(c)) ??
        chList[0] ??
        null;
      return preferred?.id ?? null;
    });
  }, [channelsQuery.data, initialChannelId]);

  useEffect(() => {
    if (
      initialChannelId > 0 &&
      initialChannelId !== initialSelectedRef.current &&
      channels.some((c) => c.id === initialChannelId)
    ) {
      initialSelectedRef.current = initialChannelId;
      setOpenId(initialChannelId);
    }
  }, [initialChannelId, channels]);

  useEffect(() => {
    if (renamingChannelId !== null) {
      requestAnimationFrame(() => renameInputRef.current?.focus());
    }
  }, [renamingChannelId]);

  useEffect(() => {
    if (editingId !== null) {
      requestAnimationFrame(() => editTextareaRef.current?.focus());
    }
  }, [editingId]);

  useEffect(() => {
    if (promotingMsg !== null) {
      requestAnimationFrame(() => promoteInputRef.current?.focus());
    }
  }, [promotingMsg]);

  useEffect(() => {
    if (showCreateChannel) {
      requestAnimationFrame(() => newChannelInputRef.current?.focus());
    } else {
      setNewChannelName('');
      setNewChannelKind('text');
    }
  }, [showCreateChannel]);

  useEffect(() => {
    if (showSearch) {
      requestAnimationFrame(() => searchInputRef.current?.focus());
    }
  }, [showSearch]);

  const activeChannel = useMemo(
    () => channels.find((c) => c.id === openId) ?? null,
    [channels, openId],
  );
  const activeChannelId = activeChannel?.id ?? null;
  activeChannelIdRef.current = activeChannelId;
  const activeIsText = activeChannel !== null && carriesMessages(activeChannel);

  useEffect(() => {
    onActiveChannelChange?.(activeChannel);
  }, [activeChannel, onActiveChannelChange]);

  const loadChannelMessages = useCallback(async (channelId: number | null, isText: boolean) => {
    loadAbortRef.current?.abort();
    const seq = ++loadSeqRef.current;
    setStreamWarning(null);
    setProblem(null);
    setReplyTarget(null);
    setEditingId(null);
    setPromotingMsg(null);
    setOpenReactionPickerFor(null);
    setPendingFile(null);
    if (channelId === null || !isText) {
      setMessages([]);
      setHasOlder(false);
      setLoadingOlder(false);
      setLoadingMessages(false);
      return;
    }
    setMessages([]);
    setHasOlder(false);
    setLoadingOlder(false);
    setLoadingMessages(true);
    const ctrl = new AbortController();
    loadAbortRef.current = ctrl;
    try {
      const rows = await api.get<ChatMessage[]>(
        `/api/channels/${channelId}/messages?limit=${MESSAGE_PAGE}`,
        ctrl.signal,
      );
      if (seq !== loadSeqRef.current || ctrl.signal.aborted) return;
      setMessages(rows);
      setHasOlder(hasOlderMessages(rows.length));
    } catch (err) {
      if (seq !== loadSeqRef.current || ctrl.signal.aborted) return;
      setProblem(describeActionFailure('대화 내역 불러오기', statusOf(err), detailOf(err)));
    } finally {
      if (seq === loadSeqRef.current && !ctrl.signal.aborted) {
        setLoadingMessages(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadChannelMessages(activeChannelId, activeIsText);
  }, [activeChannelId, activeIsText, loadChannelMessages]);

  useLayoutEffect(() => {
    const box = streamBoxRef.current;
    const restore = pendingScrollRestoreRef.current;
    if (box !== null && restore !== null) {
      pendingScrollRestoreRef.current = null;
      box.scrollTop = restore.scrollTop + (box.scrollHeight - restore.scrollHeight);
      prevMessagesRef.current = messages;
      return;
    }
    const intent = scrollIntentFor(prevMessagesRef.current, messages);
    prevMessagesRef.current = messages;
    if (box === null) return;
    if (intent === 'to-bottom') {
      box.scrollTop = box.scrollHeight;
    }
  }, [messages]);

  // 실시간 WebSocket 스트림 — 자동 지수 백오프 재연결 + 연결 끊김 시 가시성 기반 폴링 폴백
  useEffect(() => {
    setWsConnected(false);
    if (activeChannelId === null || !activeIsText) return;
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${window.location.host}/api/channels/${activeChannelId}/stream`;
    let onPurpose = false;
    let openedOnce = false;
    let wsOpen = false;
    let attempts = 0;
    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    const connect = () => {
      if (onPurpose) return;
      const sock = new WebSocket(url);
      ws = sock;
      sock.onopen = () => {
        if (ws !== sock) return;
        const wasReconnect = openedOnce;
        openedOnce = true;
        wsOpen = true;
        setWsConnected(true);
        attempts = 0;
        setStreamWarning(null);
        // 끊겼다가 다시 붙은 경우 누락된 메시지를 즉시 동기화합니다.
        if (wasReconnect) {
          const channelAtReconnect = activeChannelId;
          void api
            .get<ChatMessage[]>(`/api/channels/${channelAtReconnect}/messages?limit=${MESSAGE_PAGE}`)
            .then((rows) => {
              if (onPurpose || activeChannelIdRef.current !== channelAtReconnect) return;
              setMessages((prev) => {
                if (prev.length === 0) return rows;
                const byId = new Map(prev.map((m) => [m.id, m]));
                for (const row of rows) {
                  const existing = byId.get(row.id);
                  byId.set(
                    row.id,
                    existing ? { ...row, my_reaction: row.my_reaction ?? existing.my_reaction } : row,
                  );
                }
                return sortChatMessages([...byId.values()]);
              });
            })
            .catch(() => undefined);
        }
      };
      sock.onmessage = (ev) => {
        if (ws !== sock) return;
        try {
          const frame = JSON.parse(String(ev.data)) as StreamFrame;
          const incoming = frame.message;
          if (!incoming || typeof incoming.id !== 'number') return;
          setMessages((prev) => {
            const exists = prev.some((m) => m.id === incoming.id);
            if (exists) {
              return prev.map((m) =>
                m.id === incoming.id
                  ? {
                      ...incoming,
                      my_reaction: incoming.my_reaction ?? m.my_reaction,
                    }
                  : m,
              );
            }
            if (frame.kind === 'message' || frame.kind === undefined) {
              return sortChatMessages([...prev, incoming]);
            }
            return prev;
          });
        } catch {
          // ignore invalid frames
        }
      };
      sock.onclose = (ev) => {
        if (ws !== sock) return;
        wsOpen = false;
        setWsConnected(false);
        if (onPurpose) return;
        // 인증 만료(1008) 또는 권한 회수/보관(4003)은 무한 재연결하지 않습니다.
        if (ev.code === 1008 || ev.code === 4003) {
          setStreamWarning(
            ev.code === 1008
              ? '로그인이 만료되었습니다. 새로고침해 다시 로그인해 주세요.'
              : ev.reason || '이 채널의 실시간 연결이 종료되었습니다.',
          );
          return;
        }
        attempts += 1;
        if (openedOnce || attempts >= 2) {
          setStreamWarning(streamClosedNote(false));
        }
        const delayMs = Math.min(15_000, 1000 * 2 ** (attempts - 1));
        reconnectTimer = setTimeout(connect, delayMs);
      };
    };

    connect();

    // WS 가 닫혀 있는 동안 탭이 보이면 8초마다 최신 메시지를 동기화합니다.
    const pollTimer = setInterval(() => {
      if (onPurpose || wsOpen || document.visibilityState !== 'visible') return;
      const channelAtPoll = activeChannelId;
      void api
        .get<ChatMessage[]>(`/api/channels/${channelAtPoll}/messages?limit=${MESSAGE_PAGE}`)
        .then((rows) => {
          if (onPurpose || activeChannelIdRef.current !== channelAtPoll) return;
          setMessages((prev) => {
            if (prev.length === 0) return rows;
            const byId = new Map(prev.map((m) => [m.id, m]));
            for (const row of rows) {
              const existing = byId.get(row.id);
              byId.set(row.id, existing ? { ...row, my_reaction: row.my_reaction ?? existing.my_reaction } : row);
            }
            return sortChatMessages([...byId.values()]);
          });
        })
        .catch(() => undefined);
    }, 8000);

    return () => {
      onPurpose = true;
      setWsConnected(false);
      if (reconnectTimer !== null) clearTimeout(reconnectTimer);
      clearInterval(pollTimer);
      ws?.close();
    };
  }, [activeChannelId, activeIsText, wsNonce]);

  const handleSelectChannel = (channelId: number) => {
    initialSelectedRef.current = channelId;
    setOpenId(channelId);
    onChannelUrlSync?.(channelId);
  };

  const handleLoadOlder = async () => {
    if (activeChannelId === null || loadingOlder) return;
    const cursor = olderCursor(messages);
    if (cursor === null) return;
    const seqAtStart = loadSeqRef.current;
    const signal = loadAbortRef.current?.signal;
    const box = streamBoxRef.current;
    const prevScrollHeight = box?.scrollHeight ?? 0;
    const prevScrollTop = box?.scrollTop ?? 0;
    setLoadingOlder(true);
    try {
      const older = await api.get<ChatMessage[]>(
        `/api/channels/${activeChannelId}/messages?limit=${MESSAGE_PAGE}&before_id=${cursor}`,
        signal,
      );
      if (seqAtStart !== loadSeqRef.current || signal?.aborted) return;
      if (box !== null) {
        pendingScrollRestoreRef.current = { scrollHeight: prevScrollHeight, scrollTop: prevScrollTop };
      }
      setMessages((prev) => prependOlder(older, prev));
      setHasOlder(hasOlderMessages(older.length));
    } catch (err) {
      if (seqAtStart !== loadSeqRef.current || signal?.aborted) return;
      setProblem(describeActionFailure('이전 대화 불러오기', statusOf(err), detailOf(err)));
    } finally {
      if (seqAtStart === loadSeqRef.current && !signal?.aborted) {
        setLoadingOlder(false);
      }
    }
  };

  const activeMentionToken = useMemo(() => {
    const before = draft.slice(0, Math.min(cursorPos, draft.length));
    const hit = /(?:^|\s)(@([^\s@]*))$/.exec(before);
    if (!hit) return null;
    const token = hit[1] ?? '@';
    const query = (hit[2] ?? '').trim().toLowerCase();
    return {
      start: before.length - token.length,
      end: before.length,
      query,
    };
  }, [draft, cursorPos]);

  const filteredMentionMembers = useMemo(() => {
    if (!activeMentionToken || activeMentionToken.query === '') return members;
    return members.filter(
      (m) =>
        m.name.toLowerCase().includes(activeMentionToken.query) ||
        labelInList(m, members).toLowerCase().includes(activeMentionToken.query),
    );
  }, [members, activeMentionToken]);

  const mentionBarVisible =
    (showMentionBar || (activeMentionToken !== null && !mentionDismissed)) &&
    filteredMentionMembers.length > 0;

  useEffect(() => {
    setMentionIndex(0);
  }, [activeMentionToken?.query, filteredMentionMembers.length, showMentionBar]);

  useEffect(() => {
    if (activeMentionToken === null) setMentionDismissed(false);
  }, [activeMentionToken]);

  const insertMention = (name: string) => {
    const el = composerRef.current;
    const pos = el?.selectionStart ?? cursorPos;
    const end = el?.selectionEnd ?? pos;
    let next = '';
    let nextCaret = 0;

    if (activeMentionToken !== null) {
      const replacement = `@${name} `;
      next = draft.slice(0, activeMentionToken.start) + replacement + draft.slice(activeMentionToken.end);
      nextCaret = activeMentionToken.start + replacement.length;
    } else {
      const safePos = Math.min(Math.max(0, pos), draft.length);
      const safeEnd = Math.min(Math.max(safePos, end), draft.length);
      const needsSpace = safePos > 0 && !/\s$/.test(draft.slice(0, safePos));
      const insertion = `${needsSpace ? ' ' : ''}@${name} `;
      next = draft.slice(0, safePos) + insertion + draft.slice(safeEnd);
      nextCaret = safePos + insertion.length;
    }

    setDraft(next);
    setCursorPos(nextCaret);
    setShowMentionBar(false);
    setMentionDismissed(false);
    requestAnimationFrame(() => {
      composerRef.current?.focus();
      composerRef.current?.setSelectionRange(nextCaret, nextCaret);
    });
  };

  const pickAttachmentFile = (file: File | undefined | null) => {
    if (!file) return;
    const bad = attachmentProblem(file);
    if (bad !== null) {
      setProblem(bad);
      return;
    }
    setProblem(null);
    setPendingFile(file);
    composerRef.current?.focus();
  };

  const handleComposerPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    for (const item of Array.from(items)) {
      if (item.kind === 'file') {
        const f = item.getAsFile();
        if (f) {
          e.preventDefault();
          pickAttachmentFile(f);
          return;
        }
      }
    }
  };

  const handleDropFile = (e: DragEvent<HTMLElement>) => {
    e.preventDefault();
    setDragOverStream(false);
    const f = e.dataTransfer?.files?.[0];
    if (f) pickAttachmentFile(f);
  };

  const canSendNow =
    activeChannel !== null &&
    carriesMessages(activeChannel) &&
    draft.length <= MAX_BODY &&
    (canSend(draft, activeChannel) || pendingFile !== null);

  const handleSend = async () => {
    if (!canSendNow || activeChannel === null || sending) return;
    setProblem(null);

    if (pendingFile === null && me) {
      if (textSendBusyRef.current) return;
      textSendBusyRef.current = true;
      const trimmed = draft.trim();
      const prevReply = replyTarget;
      const targetChannelId = activeChannel.id;
      const tempId = --tempIdRef.current;
      const optimistic: ChatMessage = {
        id: tempId,
        channel_id: targetChannelId,
        author_id: me.user_id,
        author_name: me.name,
        body: trimmed,
        reply_to_id: prevReply?.id ?? null,
        created_at: new Date().toISOString(),
        edited_at: null,
        deleted: false,
        mentions: members.filter((m) => trimmed.includes(`@${m.name}`)).map((m) => m.name),
        reactions: [],
        my_reaction: null,
        attachments: [],
      };
      setDraft('');
      setReplyTarget(null);
      setShowMentionBar(false);
      setMessages((prev) => sortChatMessages([...prev, optimistic]));
      composerRef.current?.focus();

      try {
        const created = await chatMutations.sendMessage.mutateAsync({
          channelId: targetChannelId,
          body: trimmed,
          replyToId: prevReply?.id ?? null,
        });
        if (activeChannelIdRef.current !== targetChannelId) return;
        setMessages((prev) => {
          const withoutTemp = prev.filter((m) => m.id !== tempId);
          return sortChatMessages(
            withoutTemp.some((m) => m.id === created.id)
              ? withoutTemp.map((m) => (m.id === created.id ? created : m))
              : [...withoutTemp, created],
          );
        });
      } catch (err) {
        if (activeChannelIdRef.current !== targetChannelId) return;
        setMessages((prev) => prev.filter((m) => m.id !== tempId));
        setDraft((cur) => (cur === '' ? trimmed : cur));
        setReplyTarget((cur) => cur ?? prevReply);
        setProblem(describeActionFailure('메시지 보내기', statusOf(err), detailOf(err)));
      } finally {
        textSendBusyRef.current = false;
      }
      return;
    }

    const targetChannelId = activeChannel.id;
    setSending(true);
    let created: ChatMessage;
    try {
      if (pendingFile !== null) {
        created = await chatMutations.uploadAttachment.mutateAsync({
          channelId: targetChannelId,
          file: pendingFile,
          body: draft.trim(),
          replyToId: replyTarget?.id ?? null,
        });
      } else {
        created = await chatMutations.sendMessage.mutateAsync({
          channelId: targetChannelId,
          body: draft.trim(),
          replyToId: replyTarget?.id ?? null,
        });
      }
    } catch (err) {
      if (activeChannelIdRef.current === targetChannelId) {
        setProblem(
          describeActionFailure(
            pendingFile !== null ? '첨부 파일 보내기' : '메시지 보내기',
            statusOf(err),
            detailOf(err),
          ),
        );
      }
      setSending(false);
      return;
    }
    setSending(false);
    if (activeChannelIdRef.current !== targetChannelId) return;
    setMessages((prev) => (prev.some((m) => m.id === created.id) ? prev : sortChatMessages([...prev, created])));
    setDraft('');
    setPendingFile(null);
    setReplyTarget(null);
    setShowMentionBar(false);
    composerRef.current?.focus();
  };

  const handleSaveEdit = async (messageId: number) => {
    if (chatMutations.editMessage.isPending) return;
    const trimmed = editDraft.trim();
    if (trimmed === '') {
      setProblem('수정할 메시지 내용을 입력해 주세요.');
      return;
    }
    if (trimmed.length > MAX_BODY) {
      setProblem(`메시지는 ${MAX_BODY}자까지 입력할 수 있습니다.`);
      return;
    }
    setProblem(null);
    try {
      const updated = await chatMutations.editMessage.mutateAsync({
        messageId,
        body: trimmed,
      });
      setMessages((prev) => prev.map((m) => (m.id === updated.id ? updated : m)));
      setEditingId(null);
      setEditDraft('');
    } catch (err) {
      setProblem(describeActionFailure('메시지 고치기', statusOf(err), detailOf(err)));
    }
  };

  const handleDeleteMessage = async (messageId: number) => {
    const ok = await confirmAction({
      title: '메시지 삭제',
      message: '이 메시지를 지울까요?',
      confirmLabel: '삭제',
      tone: 'danger',
    });
    if (!ok) return;
    setProblem(null);
    const snapshot = messages.find((m) => m.id === messageId) ?? null;
    if (editingId === messageId) {
      setEditingId(null);
      setEditDraft('');
    }
    if (promotingMsg?.id === messageId) setPromotingMsg(null);
    if (replyTarget?.id === messageId) setReplyTarget(null);
    setMessages((prev) =>
      prev.map((m) =>
        m.id === messageId
          ? { ...m, deleted: true, body: '', attachments: [], reactions: [], my_reaction: null }
          : m,
      ),
    );
    try {
      const deleted = await chatMutations.deleteMessage.mutateAsync(messageId);
      setMessages((prev) =>
        prev.map((m) => (m.id === messageId ? { ...m, ...deleted, deleted: true, body: '', attachments: [] } : m)),
      );
    } catch (err) {
      if (snapshot !== null) {
        setMessages((prev) => prev.map((m) => (m.id === messageId ? snapshot : m)));
      }
      setProblem(describeActionFailure('메시지 지우기', statusOf(err), detailOf(err)));
    }
  };

  const handleToggleReaction = async (message: ChatMessage, mark: string) => {
    if (reactionBusyRef.current.has(message.id)) return;
    reactionBusyRef.current.add(message.id);
    setProblem(null);
    setOpenReactionPickerFor(null);
    const prevMessage = message;
    const nextMark = message.my_reaction === mark ? null : mark;
    const optimisticReactions = (() => {
      const counts = new Map(message.reactions.map((r) => [r.mark, { ...r }]));
      if (message.my_reaction) {
        const cur = counts.get(message.my_reaction);
        if (cur) {
          if (cur.count <= 1) counts.delete(message.my_reaction);
          else counts.set(message.my_reaction, { ...cur, count: cur.count - 1 });
        }
      }
      if (nextMark !== null) {
        const cur = counts.get(nextMark);
        const choice = reactionChoices.find((c) => c.mark === nextMark);
        if (cur) {
          counts.set(nextMark, { ...cur, count: cur.count + 1 });
        } else {
          counts.set(nextMark, {
            mark: nextMark,
            label: choice?.label ?? nextMark,
            count: 1,
          });
        }
      }
      // 불변식 #1: 반응 수 순으로 정렬하지 않고 고정 선택지 순서(reactionChoices)를 유지한다.
      const order = new Map(reactionChoices.map((c, idx) => [c.mark, idx]));
      return [...counts.values()].sort(
        (a, b) => (order.get(a.mark) ?? 999) - (order.get(b.mark) ?? 999),
      );
    })();
    setMessages((prev) =>
      prev.map((m) =>
        m.id === message.id
          ? { ...m, reactions: optimisticReactions, my_reaction: nextMark }
          : m,
      ),
    );
    try {
      const updated = await chatMutations.setReaction.mutateAsync({
        messageId: message.id,
        mark: nextMark,
      });
      setMessages((prev) => prev.map((m) => (m.id === updated.id ? updated : m)));
    } catch (err) {
      setMessages((prev) => prev.map((m) => (m.id === prevMessage.id ? prevMessage : m)));
      setProblem(describeActionFailure('반응 남기기', statusOf(err), detailOf(err)));
    } finally {
      reactionBusyRef.current.delete(message.id);
    }
  };

  const quickCreateChannel = async (name: string, kind = 'text') => {
    const trimmed = name.trim().replace(/^#+/, '');
    if (trimmed === '' || creatingChannel) return;
    setCreatingChannel(true);
    setProblem(null);
    try {
      const created = await chatMutations.createChannel.mutateAsync({
        name: trimmed,
        kind,
      });
      setChannels((prev) => (prev.some((c) => c.id === created.id) ? prev : [...prev, created]));
      setNewChannelName('');
      setShowCreateChannel(false);
      handleSelectChannel(created.id);
    } catch (err) {
      setProblem(describeActionFailure('채널 만들기', statusOf(err), detailOf(err)));
    } finally {
      setCreatingChannel(false);
    }
  };

  const handleRenameChannel = async (channelId: number) => {
    if (chatMutations.renameChannel.isPending) return;
    const trimmed = renameChannelDraft.trim().replace(/^#+/, '');
    if (trimmed === '') {
      setProblem('채널 이름을 입력해 주세요.');
      return;
    }
    setProblem(null);
    try {
      const updated = await chatMutations.renameChannel.mutateAsync({ channelId, name: trimmed });
      setChannels((prev) => prev.map((c) => (c.id === channelId ? updated : c)));
      setRenamingChannelId(null);
      setRenameChannelDraft('');
    } catch (err) {
      setProblem(describeActionFailure('채널 이름 바꾸기', statusOf(err), detailOf(err)));
    }
  };

  const handleArchiveChannel = async (channel: ChatChannel) => {
    if (chatMutations.archiveChannel.isPending) return;
    const ok = await confirmAction({
      title: '채널 삭제',
      message: `${channelTitle(channel)} 채널을 목록에서 지울까요? 기존 대화 기록은 보존됩니다.`,
      confirmLabel: '삭제',
      tone: 'danger',
    });
    if (!ok) {
      return;
    }
    setProblem(null);
    try {
      await chatMutations.archiveChannel.mutateAsync(channel.id);
      const remaining = channels.filter((c) => c.id !== channel.id);
      setChannels(remaining);
      if (openId === channel.id) {
        const fallback = remaining.find((c) => carriesMessages(c)) ?? remaining[0] ?? null;
        setOpenId(fallback?.id ?? null);
        onChannelUrlSync?.(fallback?.id ?? null);
      }
    } catch (err) {
      setProblem(describeActionFailure('채널 지우기', statusOf(err), detailOf(err)));
    }
  };

  const handleMoveChannel = async (index: number, delta: -1 | 1) => {
    if (chatMutations.reorderChannels.isPending) return;
    const targetIndex = index + delta;
    if (targetIndex < 0 || targetIndex >= channels.length) return;
    const prevSnapshot = channels;
    const reordered = [...channels];
    const [picked] = reordered.splice(index, 1);
    if (picked === undefined) return;
    reordered.splice(targetIndex, 0, picked);
    setChannels(reordered);
    try {
      await chatMutations.reorderChannels.mutateAsync(reordered.map((c) => c.id));
    } catch (err) {
      setChannels(prevSnapshot);
      setProblem(describeActionFailure('채널 순서 바꾸기', statusOf(err), detailOf(err)));
    }
  };

  const handleSearch = async () => {
    if (!canSearch(searchQuery, null) || searching) return;
    const trimmed = searchQuery.trim();
    setSearching(true);
    setProblem(null);
    try {
      const hits = await api.get<ChatMessageSearchHit[]>(
        `/api/projects/${projectId}/messages/search?q=${encodeURIComponent(trimmed)}`,
      );
      setSubmittedSearchQuery(trimmed);
      setSearchHits(hits);
    } catch (err) {
      setProblem(describeActionFailure('대화 찾기', statusOf(err), detailOf(err)));
    } finally {
      setSearching(false);
    }
  };

  const handleStartVoiceMeeting = async (channel: ChatChannel) => {
    if (creatingVoiceMeeting) return;
    setCreatingVoiceMeeting(true);
    setProblem(null);
    try {
      const created = await chatMutations.startVoiceMeeting.mutateAsync({
        title: `${channel.name} 회의`,
        channelId: channel.id,
      });
      go(`/meeting/${created.meeting_id}/lobby`);
    } catch (err) {
      setProblem(describeActionFailure('새 회의 열기', statusOf(err), detailOf(err)));
    } finally {
      setCreatingVoiceMeeting(false);
    }
  };

  const closePromoteForm = () => {
    promoteDraftSeqRef.current += 1;
    setPromotingMsg(null);
    setPromoteDraftLoading(false);
    setPromoteDraftError(null);
    setPromoteDraftHint(null);
  };

  const startPromoteToTask = (msg: ChatMessage) => {
    const seq = ++promoteDraftSeqRef.current;
    promoteDirtyRef.current = { title: false, due: false, assignees: false };
    const fallbackTitle =
      msg.attachments && msg.attachments.length > 0
        ? `[첨부] ${msg.attachments[0]!.filename}`
        : '채팅에서 등록한 업무';
    const cleanTitle = msg.body
      .replace(/@\S+\s*/g, '')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 80);
    const mentionedIds = members
      .filter((m) => msg.mentions.includes(m.name))
      .map((m) => m.user_id);
    setPromotingMsg(msg);
    setPromoteTitle(cleanTitle || msg.body.slice(0, 60) || fallbackTitle);
    setPromoteStatus('todo');
    setPromoteDeadline('');
    setPromoteAssignees(mentionedIds);
    setPromoteDraftHint(null);
    setPromoteDraftError(null);
    if (msg.body.trim()) {
      setPromoteDraftLoading(true);
      void draftTaskMutation
        .mutateAsync({ message_text: msg.body })
        .then((draft) => {
          // FE-004: 다른 메시지로 전환되었거나 폼이 닫힌 뒤 도착한 지연 응답 무시 + 수동 수정 필드 보존
          if (seq !== promoteDraftSeqRef.current) return;
          setPromoteDraftHint(draft);
          if (draft.suggested_title && !promoteDirtyRef.current.title) {
            setPromoteTitle(draft.suggested_title);
          }
          if (draft.suggested_due_date && !promoteDirtyRef.current.due) {
            setPromoteDeadline(draft.suggested_due_date);
          }
          if (
            draft.suggested_assignee_id &&
            mentionedIds.length === 0 &&
            !promoteDirtyRef.current.assignees
          ) {
            setPromoteAssignees([draft.suggested_assignee_id]);
          }
        })
        .catch(() => {
          if (seq !== promoteDraftSeqRef.current) return;
          setPromoteDraftError('AI 초안 분석을 불러오지 못했습니다. 직접 입력해 등록할 수 있습니다.');
        })
        .finally(() => {
          if (seq === promoteDraftSeqRef.current) {
            setPromoteDraftLoading(false);
          }
        });
    } else {
      setPromoteDraftLoading(false);
    }
  };

  const handlePromoteTask = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!promotingMsg || !promoteTitle.trim() || promoting) return;
    setPromoting(true);
    setProblem(null);
    try {
      const created = await taskMutations.createTask.mutateAsync({
        title: promoteTitle.trim(),
        status: promoteStatus,
        priority: PRIORITY_DEFAULT,
        deadline: promoteDeadline ? promoteDeadline : null,
        assignee_ids: promoteAssignees,
      });
      setPromotedLinks((prev) => ({
        ...prev,
        [promotingMsg.id]: { id: created.id, title: created.title },
      }));
      closePromoteForm();
    } catch (err) {
      setProblem(describeActionFailure('채팅에서 칸반 업무 만들기', statusOf(err), detailOf(err)));
    } finally {
      setPromoting(false);
    }
  };

  const groups = useMemo(() => dayGroups(messages), [messages]);
  const emptyInfo = describeEmptyChannel();
  // 빈 입력일 때는 불필요한 경고를 띄우지 않고, 4000자 초과 등 실제 문제일 때만 안내합니다.
  const sendReason = sendBlockedReason(draft, activeChannel);
  const searchAllowed = canSearch(searchQuery, null);
  const searchReason = blockedReason(searchQuery, null);
  const createChannelBlocked = newChannelName.trim().replace(/^#+/, '') === '' || creatingChannel;
  const loadFailed =
    channelsQuery.isError ? describeLoadFailure('채널 목록', statusOf(channelsQuery.error)) : null;
  const loading = channelsQuery.isPending;
  const selectedKindHint = channelKinds.find((k) => k.kind === newChannelKind)?.hint;

  return (
    <div
      className={embedded ? 'tf-chat-wrap tf-chat-wrap--embedded' : 'tf-chat-wrap'}
      onKeyDown={(e) => {
        if (isImeComposing(e)) return;
        if (e.key === 'Escape') {
          if (openReactionPickerFor !== null) setOpenReactionPickerFor(null);
          else if (editingId !== null) {
            setEditingId(null);
            setEditDraft('');
          } else if (promotingMsg !== null) closePromoteForm();
          else if (replyTarget !== null) setReplyTarget(null);
        }
      }}
    >
      {embedded && (
        <div className="tf-chat-embedded-bar">
          <span className="t12 muted">
            {activeChannel
              ? `${channelTitle(activeChannel)} · ${
                  !activeIsText
                    ? '음성 채널'
                    : streamWarning
                      ? '재연결 중…'
                      : wsConnected
                        ? '실시간 동기화됨'
                        : '연결 중…'
                }`
              : '프로젝트 채팅'}
          </span>
          {loadFailed === null && (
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
          )}
        </div>
      )}

      {/* A11Y-003: 오류 라이브 영역을 항상 마운트해 동적 에러가 스크린리더에 즉시 읽히도록 보장합니다. */}
      <div className="tf-chat-live-slot" aria-live="assertive" aria-atomic="true">
        {loadFailed !== null && (
          <Problem>
            <span>{loadFailed}</span>{' '}
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => void channelsQuery.refetch()}
            >
              다시 시도
            </button>
          </Problem>
        )}
        {problem !== null && (
          <Problem>
            <span>{problem}</span>{' '}
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => setProblem(null)}
            >
              닫기
            </button>
          </Problem>
        )}
      </div>
      {streamWarning !== null && (
        <div className="tf-chat-banner" role="status">
          <span>{streamWarning}</span>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => {
              setWsNonce((n) => n + 1);
              void loadChannelMessages(activeChannelId, activeIsText);
            }}
          >
            다시 연결
          </button>
        </div>
      )}

      {loading && loadFailed === null && (
        <div className="tf-loading-card" role="status">
          채널과 대화를 불러오는 중입니다…
        </div>
      )}

      {!loading && loadFailed === null && (
        <div className={`tf-chat-layout${embedded ? ' tf-chat-layout--embedded' : ''}${mobileChannelsOpen ? ' is-channels-open' : ''}`}>
          {/* 모바일 전용: 접이식 채널 전환 바 (대화 화면을 가리지 않음) */}
          <div className="tf-chat-mobile-chbar">
            <button
              type="button"
              className="tf-chat-mobile-chbtn"
              aria-expanded={mobileChannelsOpen}
              onClick={() => setMobileChannelsOpen((prev) => !prev)}
            >
              <span className="tf-chat-channel-badge">
                {activeChannel ? (carriesMessages(activeChannel) ? '#' : '음성') : '#'}
              </span>
              <span className="tf-chat-mobile-chbtn__name">
                {activeChannel?.name ?? '채널 선택'}
              </span>
              <span className="t12 muted">채널 {channels.length}개 · {mobileChannelsOpen ? '접기 ▲' : '전환 ▼'}</span>
            </button>
          </div>
          {/* 왼쪽: 채널 목록 */}
          <aside className="tf-chat-sidebar" aria-label="채널 목록">
            <div className="tf-chat-sidebar__head">
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '6px' }}>
                <span className="tf-chat-sidebar__title">채널 ({channels.length})</span>
                {mentionsQuery.isSuccess && mentionTotal > 0 && (
                  <span
                    className="meta-chip meta-chip--highlight num"
                    style={{ fontSize: '11px', padding: '1px 6px' }}
                    title="이 프로젝트에서 나를 @멘션한 전체 메시지 수"
                  >
                    나를 멘션한 글 {mentionTotal}건
                  </span>
                )}
              </div>
              <span className="tf-chat-sidebar__note">일상 대화는 기여도에 반영되지 않습니다</span>
            </div>

            {showCreateChannel && (
              <div className="tf-chat-box" role="region" aria-label="새 채널 만들기">
                <label className="field__label" htmlFor="tf-chat-new-name">
                  채널 이름
                </label>
                <input
                  ref={newChannelInputRef}
                  id="tf-chat-new-name"
                  type="text"
                  className="input"
                  placeholder="예: 디자인-논의"
                  value={newChannelName}
                  onChange={(e) => setNewChannelName(e.target.value)}
                  onKeyDown={(e) => {
                    if (isImeComposing(e)) return;
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      void quickCreateChannel(newChannelName, newChannelKind);
                    } else if (e.key === 'Escape') {
                      setShowCreateChannel(false);
                    }
                  }}
                />
                {channelKinds.length > 0 && (
                  <div className="tf-chat-kind-row" role="radiogroup" aria-label="채널 종류">
                    {channelKinds.map((k) => (
                      <label key={k.kind} className="tf-chat-kind-opt">
                        <input
                          type="radio"
                          name="tf-chat-kind"
                          checked={newChannelKind === k.kind}
                          onChange={() => setNewChannelKind(k.kind)}
                        />
                        <span>{k.label}</span>
                      </label>
                    ))}
                  </div>
                )}
                {selectedKindHint && <span className="tf-muted-note">{selectedKindHint}</span>}
                <div className="tf-row-actions">
                  <button
                    type="button"
                    className="btn btn--primary btn--sm"
                    aria-disabled={createChannelBlocked}
                    aria-describedby={
                      createChannelBlocked && newChannelName !== ''
                        ? createChannelReasonId
                        : undefined
                    }
                    onClick={() => void quickCreateChannel(newChannelName, newChannelKind)}
                  >
                    {creatingChannel ? '만드는 중…' : '만들기'}
                  </button>
                  <button
                    type="button"
                    className="btn btn--ghost btn--sm"
                    onClick={() => {
                      setShowCreateChannel(false);
                      setNewChannelName('');
                    }}
                  >
                    취소
                  </button>
                </div>
                {createChannelBlocked && newChannelName !== '' && (
                  <span id={createChannelReasonId} className="tf-muted-note">
                    채널 이름을 입력하면 만들 수 있습니다.
                  </span>
                )}
              </div>
            )}

            <ul className="tf-chat-channel-list">
              {channels.map((ch, idx) => {
                const isSelected = ch.id === openId;
                const isRenaming = renamingChannelId === ch.id;
                return (
                  <li
                    key={ch.id}
                    className={`tf-chat-channel-item ${isSelected ? 'tf-chat-channel-item--active' : ''}`}
                  >
                    {isRenaming ? (
                      <div className="tf-chat-rename-row">
                        <input
                          ref={renameInputRef}
                          type="text"
                          className="input"
                          aria-label="새 채널 이름"
                          value={renameChannelDraft}
                          onChange={(e) => setRenameChannelDraft(e.target.value)}
                          onKeyDown={(e) => {
                            if (isImeComposing(e)) return;
                            if (e.key === 'Enter') {
                              e.preventDefault();
                              void handleRenameChannel(ch.id);
                            } else if (e.key === 'Escape') {
                              setRenamingChannelId(null);
                            }
                          }}
                        />
                        <button
                          type="button"
                          className="btn btn--primary btn--sm"
                          disabled={chatMutations.renameChannel.isPending}
                          onClick={() => void handleRenameChannel(ch.id)}
                        >
                          저장
                        </button>
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          onClick={() => setRenamingChannelId(null)}
                        >
                          취소
                        </button>
                      </div>
                    ) : (
                      <div className="tf-chat-channel-row">
                        <button
                          type="button"
                          className="tf-chat-channel-btn"
                          aria-current={isSelected ? 'page' : undefined}
                          onClick={() => {
                            handleSelectChannel(ch.id);
                            setMobileChannelsOpen(false);
                          }}
                        >
                          <span className="tf-chat-channel-badge">
                            {carriesMessages(ch) ? '#' : '음성'}
                          </span>
                          <span className="tf-chat-channel-name">{ch.name}</span>
                        </button>
                        {isSelected && (
                          <div className="tf-chat-channel-tools">
                            {idx > 0 && (
                              <button
                                type="button"
                                className="tf-chat-tool-btn"
                                title="위로 옮기기"
                                aria-label={`${ch.name} 채널 위로 옮기기`}
                                disabled={chatMutations.reorderChannels.isPending}
                                onClick={() => void handleMoveChannel(idx, -1)}
                              >
                                <span aria-hidden="true">▲</span>
                              </button>
                            )}
                            {idx < channels.length - 1 && (
                              <button
                                type="button"
                                className="tf-chat-tool-btn"
                                title="아래로 옮기기"
                                aria-label={`${ch.name} 채널 아래로 옮기기`}
                                disabled={chatMutations.reorderChannels.isPending}
                                onClick={() => void handleMoveChannel(idx, 1)}
                              >
                                <span aria-hidden="true">▼</span>
                              </button>
                            )}
                            <button
                              type="button"
                              className="tf-chat-tool-btn"
                              aria-label={`${ch.name} 채널 이름 바꾸기`}
                              onClick={() => {
                                setRenamingChannelId(ch.id);
                                setRenameChannelDraft(ch.name);
                              }}
                            >
                              이름
                            </button>
                            <button
                              type="button"
                              className="tf-chat-tool-btn tf-chat-tool-btn--danger"
                              aria-label={`${ch.name} 채널 지우기`}
                              disabled={chatMutations.archiveChannel.isPending}
                              onClick={() => void handleArchiveChannel(ch)}
                            >
                              지우기
                            </button>
                          </div>
                        )}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          </aside>

          {/* 오른쪽: 검색 바(열림 시) + 메시지 스트림 + 입력창 */}
          <section
            className={`tf-chat-main${dragOverStream ? ' tf-chat-main--drag' : ''}`}
            aria-label="대화창"
            onDragOver={(e) => {
              if (!activeIsText) return;
              if (e.dataTransfer?.types?.includes('Files')) {
                e.preventDefault();
                setDragOverStream(true);
              }
            }}
            onDragLeave={() => setDragOverStream(false)}
            onDrop={activeIsText ? handleDropFile : undefined}
          >
            {showSearch && (
              <div className="tf-chat-search-panel" role="search" aria-label="대화 찾기">
                <div className="tf-chat-search-row">
                  <input
                    ref={searchInputRef}
                    id="tf-chat-search-input"
                    type="search"
                    className="input"
                    aria-label="채널 메시지 검색"
                    placeholder="이 프로젝트의 대화 검색 (두 글자 이상)"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (isImeComposing(e)) return;
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        void handleSearch();
                      } else if (e.key === 'Escape') {
                        setShowSearch(false);
                      }
                    }}
                  />
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    aria-disabled={!searchAllowed || searching}
                    aria-describedby={searchReason !== null ? searchReasonId : undefined}
                    onClick={() => void handleSearch()}
                  >
                    {searching ? '찾는 중…' : '찾기'}
                  </button>
                </div>
                {searchReason !== null && (
                  <span id={searchReasonId} className="tf-muted-note">
                    {searchReason}
                  </span>
                )}
                {searchHits !== null && (
                  <div className="tf-chat-search-results">
                    {searchHits.length === 0 ? (
                      <p className="tf-muted-note">일치하는 대화가 없습니다.</p>
                    ) : (
                      searchHits.map((hit) => {
                        const channelAlive = channels.some((c) => c.id === hit.channel_id);
                        return (
                          <button
                            key={hit.message.id}
                            type="button"
                            className="tf-chat-search-hit"
                            onClick={() => {
                              if (!channelAlive) {
                                setProblem(
                                  `#${hit.channel_name} 채널은 지워져 열 수 없습니다 (대화 검색 결과만 확인할 수 있습니다).`,
                                );
                                return;
                              }
                              handleSelectChannel(hit.channel_id);
                              setShowSearch(false);
                            }}
                          >
                            <div className="tf-chat-search-hit__meta">
                              <strong>#{hit.channel_name}</strong>
                              {!channelAlive && ' (지워진 채널)'} · {hit.message.author_name} ·{' '}
                              {describeTime(hit.message.created_at)}
                            </div>
                            <div className="tf-chat-search-hit__body">
                              {excerpt(hit.message.body, submittedSearchQuery || searchQuery)}
                            </div>
                          </button>
                        );
                      })
                    )}
                  </div>
                )}
              </div>
            )}

            {activeChannel === null ? (
              <div className="empty">
                <p>
                  {channels.length === 0
                    ? '아직 열린 채널이 없습니다. 첫 채널을 만들어 팀 대화를 시작하세요.'
                    : '왼쪽 목록에서 채널을 고르면 대화 내역이 여기에 열립니다.'}
                </p>
                {channels.length === 0 && (
                  <div className="tf-row-actions" style={{ justifyContent: 'center', marginTop: 'var(--sp-3)' }}>
                    <button
                      type="button"
                      className="btn btn--primary btn--sm"
                      disabled={creatingChannel}
                      onClick={() => void quickCreateChannel('일반', 'text')}
                    >
                      + #일반 채널 바로 시작
                    </button>
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      disabled={creatingChannel}
                      onClick={() => void quickCreateChannel('회의-공지', 'text')}
                    >
                      + #회의-공지 추가
                    </button>
                  </div>
                )}
              </div>
            ) : !carriesMessages(activeChannel) ? (
              <div className="tf-chat-voice-card">
                <h2 className="tf-chat-voice-card__title">{channelTitle(activeChannel)}</h2>
                <p className="tf-chat-voice-card__desc">{voiceChannelNote(activeChannel)}</p>
                <div className="tf-row-actions">
                  <button
                    type="button"
                    className="btn btn--primary"
                    disabled={creatingVoiceMeeting}
                    onClick={() => void handleStartVoiceMeeting(activeChannel)}
                  >
                    {creatingVoiceMeeting ? '회의 여는 중…' : '새 회의 시작'}
                  </button>
                  <a
                    href={`/app/?project=${projectId}`}
                    className="btn btn--ghost"
                    onClick={(e) => handleLinkClick(e, `/?project=${projectId}`)}
                  >
                    홈에서 기존 회의 보기
                  </a>
                </div>
              </div>
            ) : (
              <>
                <header className="tf-chat-main__head">
                  <div>
                    <h2 className="tf-chat-main__title">{channelTitle(activeChannel)}</h2>
                    <span className="tf-chat-main__sub">
                      메시지 {visibleMessageCount}건{hasOlder ? '+' : ''} · 각 메시지에서 바로 칸반 업무로 등록할 수 있습니다
                    </span>
                  </div>
                </header>

                <div ref={streamBoxRef} className="tf-chat-stream">
                  {hasOlder && (
                    <div className="tf-chat-older-bar">
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        disabled={loadingOlder}
                        onClick={() => void handleLoadOlder()}
                      >
                        {loadingOlder ? '불러오는 중…' : '이전 대화 더 보기'}
                      </button>
                    </div>
                  )}

                  {loadingMessages ? (
                    <div className="tf-loading-card" role="status">
                      대화를 불러오는 중입니다…
                    </div>
                  ) : messages.length === 0 ? (
                    <div className="empty">
                      <strong>아직 대화가 없습니다</strong>
                      <p>{emptyInfo.why}</p>
                      <p>{emptyInfo.how}</p>
                    </div>
                  ) : (
                    groups.map((group) => (
                      <div key={group.date || group.label} className="tf-chat-day-group">
                        <div className="tf-chat-day-divider">
                          <span>{group.label}</span>
                        </div>
                        {group.messages.map((msg, idx) => {
                          const prev = idx > 0 ? group.messages[idx - 1] : undefined;
                          const compact = continuesRun(prev, msg);
                          const quote = quoteFor(msg.reply_to_id, messages);
                          const editable = canEdit(msg, meId);
                          const isEditing = editingId === msg.id;
                          const isPromoting = promotingMsg?.id === msg.id;
                          const promoted = promotedLinks[msg.id];
                          const availableReactions = offerableReactions(
                            reactionChoices,
                            msg.reactions,
                          );
                          const attachments = msg.attachments ?? [];

                          return (
                            <article
                              key={msg.id}
                              className={`tf-chat-msg ${compact ? 'tf-chat-msg--compact' : ''} ${
                                msg.deleted ? 'tf-chat-msg--deleted' : ''
                              }`}
                            >
                              {!compact && (
                                <header className="tf-chat-msg__head">
                                  <strong className="tf-chat-msg__author">{msg.author_name}</strong>
                                  <time className="tf-chat-msg__time" dateTime={msg.created_at}>
                                    {describeTime(msg.created_at)}
                                  </time>
                                  {msg.edited_at !== null && !msg.deleted && (
                                    <span className="tf-chat-msg__edited">({EDITED_MARK})</span>
                                  )}
                                </header>
                              )}

                              {quote !== null && (
                                <div className="tf-chat-quote">
                                  {quote.kind === 'quote' ? (
                                    <>
                                      <strong>{quote.who}</strong>: {quote.body}
                                    </>
                                  ) : (
                                    <span>{quote.note}</span>
                                  )}
                                </div>
                              )}

                              {msg.deleted ? (
                                <p className="tf-chat-msg__deleted-text">{DELETED_TEXT}</p>
                              ) : isEditing ? (
                                <div className="tf-chat-edit-box">
                                  <textarea
                                    ref={editTextareaRef}
                                    className="input tf-chat-edit-input"
                                    rows={2}
                                    aria-label="메시지 수정"
                                    value={editDraft}
                                    onChange={(e) => setEditDraft(e.target.value)}
                                    onKeyDown={(e) => {
                                      if (isImeComposing(e)) return;
                                      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                                        e.preventDefault();
                                        void handleSaveEdit(msg.id);
                                      } else if (e.key === 'Escape') {
                                        e.preventDefault();
                                        setEditingId(null);
                                        setEditDraft('');
                                      }
                                    }}
                                  />
                                  <div className="tf-row-actions">
                                    <button
                                      type="button"
                                      className="btn btn--primary btn--sm"
                                      disabled={chatMutations.editMessage.isPending}
                                      onClick={() => void handleSaveEdit(msg.id)}
                                    >
                                      저장
                                    </button>
                                    <button
                                      type="button"
                                      className="btn btn--ghost btn--sm"
                                      onClick={() => {
                                        setEditingId(null);
                                        setEditDraft('');
                                      }}
                                    >
                                      취소
                                    </button>
                                  </div>
                                </div>
                              ) : (
                                <>
                                  {msg.body !== '' && (
                                    <p className="tf-chat-msg__body">
                                      {mentionSegments(msg.body, msg.mentions).map((seg, sIdx) =>
                                        seg.mention ? (
                                          <mark key={sIdx} className="tf-chat-mention">
                                            {seg.text}
                                          </mark>
                                        ) : (
                                          <span key={sIdx}>{seg.text}</span>
                                        ),
                                      )}
                                      {compact && msg.edited_at !== null && (
                                        <span className="tf-chat-msg__edited"> ({EDITED_MARK})</span>
                                      )}
                                    </p>
                                  )}
                                  {attachments.length > 0 && (
                                    <div className="tf-chat-attachments">
                                      {attachments.map((att) => {
                                        const url = attachmentDownloadUrl('', att);
                                        if (isImageAttachment(att)) {
                                          return (
                                            <a
                                              key={att.id}
                                              href={url}
                                              target="_blank"
                                              rel="noopener noreferrer"
                                              className="tf-chat-att-img-link"
                                              title={`${att.filename} (${formatFileSize(att.size_bytes)})`}
                                            >
                                              <img
                                                src={url}
                                                alt={att.filename}
                                                loading="lazy"
                                                className="tf-chat-att-img"
                                              />
                                              <span className="t11 muted">
                                                {att.filename} · {formatFileSize(att.size_bytes)}
                                              </span>
                                            </a>
                                          );
                                        }
                                        return (
                                          <a
                                            key={att.id}
                                            href={url}
                                            download={att.filename}
                                            className="tf-chat-att-file"
                                          >
                                            <span>{att.filename}</span>
                                            <span className="t11 muted num">
                                              {formatFileSize(att.size_bytes)}
                                            </span>
                                          </a>
                                        );
                                      })}
                                    </div>
                                  )}
                                </>
                              )}

                              {promoted && (
                                <div className="tf-chat-promoted-badge">
                                  <span>칸반 등록됨: {promoted.title}</span>
                                  <a
                                    href={`/app/project/${projectId}/kanban?task=${promoted.id}`}
                                    onClick={(e) =>
                                      handleLinkClick(e, `/project/${projectId}/kanban?task=${promoted.id}`)
                                    }
                                  >
                                    보드에서 보기 →
                                  </a>
                                </div>
                              )}

                              {isPromoting && (
                                <form className="tf-chat-promote-form" onSubmit={(e) => void handlePromoteTask(e)}>
                                  <div className="tf-chat-promote-form__hdr">
                                    <strong>이 대화를 칸반 업무로 등록</strong>
                                    <span className="t11 muted">
                                      {promoteDraftLoading
                                        ? 'AI 초안 분석 중…'
                                        : '채팅에서 만든 업무로 기록됩니다'}
                                    </span>
                                  </div>
                                  {promoteDraftError && (
                                    <div className="t11 muted" role="status">
                                      {promoteDraftError}
                                    </div>
                                  )}
                                  {promoteDraftHint?.has_duplicate_warning &&
                                    promoteDraftHint.similar_existing_tasks.length > 0 && (
                                      <div className="ai-dup-warn" role="status">
                                        <strong>비슷한 업무가 이미 있어요:</strong>{' '}
                                        <span className="ai-dup-warn__links">
                                          {promoteDraftHint.similar_existing_tasks.map((t, idx) => {
                                            const label = `${t.title} (${describeStatus(t.status)} · 유사도 ${Math.round(t.similarity * 100)}%)`;
                                            const sep = idx > 0 ? ', ' : '';
                                            if (t.task_id != null && t.task_id > 0) {
                                              const to = `/project/${projectId}/kanban?task=${t.task_id}`;
                                              return (
                                                <span key={`${t.task_id}-${idx}`}>
                                                  {sep}
                                                  <a
                                                    href={`/app${to}`}
                                                    onClick={(ev) => handleLinkClick(ev, to)}
                                                  >
                                                    {label}
                                                  </a>
                                                </span>
                                              );
                                            }
                                            return (
                                              <span key={`dup-${idx}`}>
                                                {sep}
                                                {label}
                                              </span>
                                            );
                                          })}
                                        </span>
                                      </div>
                                    )}
                                  <input
                                    ref={promoteInputRef}
                                    type="text"
                                    className="input"
                                    aria-label="업무 제목"
                                    value={promoteTitle}
                                    onChange={(e) => {
                                      promoteDirtyRef.current.title = true;
                                      setPromoteTitle(e.target.value);
                                    }}
                                    required
                                  />
                                  <div className="tf-chat-promote-form__row">
                                    <Picker
                                      value={promoteStatus}
                                      allowEmpty={false}
                                      onChange={(next) => {
                                        if (next === 'todo' || next === 'in_progress') {
                                          setPromoteStatus(next);
                                        }
                                      }}
                                      options={[
                                        { value: 'todo', label: '할 일' },
                                        { value: 'in_progress', label: '진행 중' },
                                      ]}
                                      emptyLabel="할 일"
                                      ariaLabel="초기 상태"
                                    />
                                    <DatePicker
                                      id={`chat-promote-due-${msg.id}`}
                                      ariaLabel="업무 마감일(선택)"
                                      value={promoteDeadline || null}
                                      onChange={(v) => {
                                        promoteDirtyRef.current.due = true;
                                        setPromoteDeadline(v ?? '');
                                      }}
                                    />
                                  </div>
                                  {members.length > 0 && (
                                    <div className="tf-chat-mention-chips">
                                      {members.map((m) => {
                                        const active = promoteAssignees.includes(m.user_id);
                                        const label = labelInList(m, members);
                                        return (
                                          <button
                                            key={m.user_id}
                                            type="button"
                                            className={`tf-chat-mention-chip${active ? ' is-selected' : ''}`}
                                            aria-pressed={active}
                                            onClick={() => {
                                              promoteDirtyRef.current.assignees = true;
                                              setPromoteAssignees((prev) =>
                                                prev.includes(m.user_id)
                                                  ? prev.filter((id) => id !== m.user_id)
                                                  : [...prev, m.user_id],
                                              );
                                            }}
                                          >
                                            {label}
                                          </button>
                                        );
                                      })}
                                    </div>
                                  )}
                                  <div className="tf-row-actions">
                                    <button
                                      type="submit"
                                      className="btn btn--primary btn--sm"
                                      disabled={!promoteTitle.trim() || promoting}
                                    >
                                      {promoting ? '등록 중…' : '칸반에 추가'}
                                    </button>
                                    <button
                                      type="button"
                                      className="btn btn--ghost btn--sm"
                                      onClick={closePromoteForm}
                                    >
                                      취소
                                    </button>
                                  </div>
                                </form>
                              )}

                              {!msg.deleted && msg.id > 0 && (
                                <footer className="tf-chat-msg__foot">
                                  <div className="tf-chat-reactions">
                                    {msg.reactions.map((r) => {
                                      const mine = msg.my_reaction === r.mark;
                                      return (
                                        <button
                                          key={r.mark}
                                          type="button"
                                          className={`tf-chat-reaction-chip ${
                                            mine ? 'tf-chat-reaction-chip--mine' : ''
                                          }`}
                                          aria-pressed={mine}
                                          aria-label={reactionAriaLabel(r, mine)}
                                          onClick={() => void handleToggleReaction(msg, r.mark)}
                                        >
                                          <ReactionGlyph mark={r.mark} />
                                          <span>{r.label}</span>
                                          <strong>{r.count}</strong>
                                        </button>
                                      );
                                    })}

                                    {availableReactions.length > 0 && (
                                      <div className="tf-chat-reaction-picker-wrap">
                                        <button
                                          type="button"
                                          className="tf-chat-act-btn"
                                          aria-expanded={openReactionPickerFor === msg.id}
                                          onClick={() =>
                                            setOpenReactionPickerFor((cur) =>
                                              cur === msg.id ? null : msg.id,
                                            )
                                          }
                                        >
                                          + 반응
                                        </button>
                                        {openReactionPickerFor === msg.id && (
                                          <div
                                            className="tf-chat-reaction-picker"
                                            role="group"
                                            aria-label="반응 고르기"
                                          >
                                            {availableReactions.map((choice) => (
                                              <button
                                                key={choice.mark}
                                                type="button"
                                                className="tf-chat-reaction-option"
                                                onClick={() =>
                                                  void handleToggleReaction(msg, choice.mark)
                                                }
                                              >
                                                <ReactionGlyph mark={choice.mark} />
                                                <span>{choice.label}</span>
                                              </button>
                                            ))}
                                          </div>
                                        )}
                                      </div>
                                    )}
                                  </div>

                                  <div className="tf-chat-msg__actions">
                                    <button
                                      type="button"
                                      className="tf-chat-act-btn"
                                      onClick={() => {
                                        setReplyTarget(msg);
                                        composerRef.current?.focus();
                                      }}
                                    >
                                      답글
                                    </button>
                                    <DropdownMenu.Root>
                                      <DropdownMenu.Trigger asChild>
                                        <button
                                          type="button"
                                          className="tf-chat-act-btn tf-chat-act-btn--more"
                                          aria-label="메시지 더보기"
                                          title="더보기"
                                        >
                                          ⋯
                                        </button>
                                      </DropdownMenu.Trigger>
                                      <DropdownMenu.Portal>
                                        <DropdownMenu.Content className="menu" sideOffset={4} align="end">
                                          <DropdownMenu.Item
                                            className="menu__item"
                                            onSelect={() =>
                                              isPromoting ? closePromoteForm() : startPromoteToTask(msg)
                                            }
                                          >
                                            칸반 업무로 등록
                                          </DropdownMenu.Item>
                                          {editable && (
                                            <>
                                              <div className="menu__sep" />
                                              <DropdownMenu.Item
                                                className="menu__item"
                                                onSelect={() => {
                                                  setEditingId(msg.id);
                                                  setEditDraft(msg.body);
                                                }}
                                              >
                                                메시지 수정
                                              </DropdownMenu.Item>
                                              <DropdownMenu.Item
                                                className="menu__item menu__item--danger"
                                                onSelect={() => void handleDeleteMessage(msg.id)}
                                              >
                                                메시지 삭제
                                              </DropdownMenu.Item>
                                            </>
                                          )}
                                        </DropdownMenu.Content>
                                      </DropdownMenu.Portal>
                                    </DropdownMenu.Root>
                                  </div>
                                </footer>
                              )}
                            </article>
                          );
                        })}
                      </div>
                    ))
                  )}
                </div>

                {/* 하단 입력 영역 */}
                <div className="tf-chat-composer">
                  {replyTarget !== null && (
                    <div className="tf-chat-reply-bar">
                      <span>
                        <strong>{replyTarget.author_name}</strong> 님에게 답글 쓰는 중:{' '}
                        {(replyTarget.body || replyTarget.attachments?.[0]?.filename || '').slice(0, 60)}
                      </span>
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        onClick={() => setReplyTarget(null)}
                      >
                        답글 취소
                      </button>
                    </div>
                  )}

                  {pendingFile !== null && (
                    <div className="tf-chat-reply-bar" role="status">
                      <span>
                        첨부 준비됨: <strong>{pendingFile.name}</strong>{' '}
                        <span className="num muted">({formatFileSize(pendingFile.size)})</span>
                      </span>
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        onClick={() => setPendingFile(null)}
                      >
                        첨부 취소
                      </button>
                    </div>
                  )}

                  {mentionBarVisible && (
                    <div
                      id="tf-chat-mention-listbox"
                      className="tf-chat-mention-chips"
                      role="listbox"
                      aria-label="팀원 빠른 멘션"
                    >
                      <span className="t11 muted">멘션 (↑↓·Enter):</span>
                      {filteredMentionMembers.map((m, idx) => {
                        const label = labelInList(m, members);
                        const highlighted = idx === mentionIndex;
                        return (
                          <button
                            key={m.user_id}
                            id={`tf-mention-opt-${m.user_id}`}
                            type="button"
                            role="option"
                            aria-selected={highlighted}
                            className={`tf-chat-mention-chip${highlighted ? ' is-selected' : ''}`}
                            onMouseEnter={() => setMentionIndex(idx)}
                            onClick={() => insertMention(m.name)}
                          >
                            @{label}
                          </button>
                        );
                      })}
                    </div>
                  )}

                  <input
                    ref={fileInputRef}
                    type="file"
                    hidden
                    accept=".png,.jpg,.jpeg,.webp,.gif,.pdf,.zip,.docx,.xlsx,.pptx,.txt,.md,.csv,.json"
                    onChange={(e) => {
                      pickAttachmentFile(e.target.files?.[0]);
                      e.target.value = '';
                    }}
                  />

                  <div className="tf-chat-composer__row">
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm tf-chat-mention-btn"
                      title={`이미지(최대 ${Math.round(MAX_IMAGE_BYTES / (1024 * 1024))}MB) 또는 파일(최대 ${Math.round(MAX_FILE_BYTES / (1024 * 1024))}MB) 첨부`}
                      aria-label="이미지 또는 파일 첨부"
                      onClick={() => fileInputRef.current?.click()}
                    >
                      + 파일
                    </button>
                    {members.length > 0 && (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm tf-chat-mention-btn"
                        aria-expanded={showMentionBar}
                        title="팀원을 @멘션해 알림을 보냅니다"
                        onClick={() => {
                          setMentionDismissed(false);
                          setShowMentionBar((v) => !v);
                        }}
                      >
                        @ 멘션
                      </button>
                    )}
                    <textarea
                      ref={composerRef}
                      className="input tf-chat-composer__input"
                      rows={2}
                      role={mentionBarVisible ? 'combobox' : undefined}
                      aria-expanded={mentionBarVisible ? true : undefined}
                      aria-haspopup={mentionBarVisible ? 'listbox' : undefined}
                      aria-autocomplete={mentionBarVisible ? 'list' : undefined}
                      aria-label={`${channelTitle(activeChannel)}에 메시지 쓰기`}
                      aria-controls={mentionBarVisible ? 'tf-chat-mention-listbox' : undefined}
                      aria-activedescendant={
                        mentionBarVisible && filteredMentionMembers[mentionIndex]
                          ? `tf-mention-opt-${filteredMentionMembers[mentionIndex]!.user_id}`
                          : undefined
                      }
                      placeholder={`${channelTitle(activeChannel)}에 메시지 입력…`}
                      value={draft}
                      onPaste={handleComposerPaste}
                      onChange={(e) => {
                        setDraft(e.target.value);
                        setCursorPos(e.target.selectionStart ?? e.target.value.length);
                        setMentionDismissed(false);
                      }}
                      onClick={(e) => setCursorPos(e.currentTarget.selectionStart ?? draft.length)}
                      onKeyUp={(e) => setCursorPos(e.currentTarget.selectionStart ?? draft.length)}
                      onSelect={(e) => setCursorPos(e.currentTarget.selectionStart ?? draft.length)}
                      onKeyDown={(e) => {
                        if (isImeComposing(e)) return;
                        if (mentionBarVisible) {
                          if (e.key === 'ArrowDown' || e.key === 'ArrowRight') {
                            e.preventDefault();
                            setMentionIndex((i) => (i + 1) % filteredMentionMembers.length);
                            return;
                          }
                          if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') {
                            e.preventDefault();
                            setMentionIndex(
                              (i) => (i - 1 + filteredMentionMembers.length) % filteredMentionMembers.length,
                            );
                            return;
                          }
                          if (e.key === 'Enter' || e.key === 'Tab') {
                            const picked = filteredMentionMembers[mentionIndex];
                            if (picked !== undefined) {
                              e.preventDefault();
                              insertMention(picked.name);
                              return;
                            }
                          }
                          if (e.key === 'Escape') {
                            e.preventDefault();
                            setShowMentionBar(false);
                            setMentionDismissed(true);
                            return;
                          }
                        }
                        if (e.key === 'Enter' && !e.shiftKey) {
                          e.preventDefault();
                          void handleSend();
                        }
                      }}
                    />
                    <button
                      type="button"
                      className="btn btn--primary tf-chat-composer__send"
                      aria-disabled={!canSendNow || sending}
                      aria-describedby={sendReason !== null ? sendReasonId : undefined}
                      onClick={() => void handleSend()}
                    >
                      {sending ? '보내는 중…' : '보내기'}
                    </button>
                  </div>
                  {sendReason !== null && (
                    <span id={sendReasonId} className="tf-chat-composer__hint">
                      {sendReason}
                    </span>
                  )}
                </div>
              </>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
