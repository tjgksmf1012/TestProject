import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { AppShell } from '../components/AppShell.tsx';
import { Picker } from '../components/Picker.tsx';
import { Problem } from '../components/Problem.tsx';
import { statusOf } from '../api/client.ts';
import {
  useChatMessageSearch,
  useFilteredProjectSearch,
  useMembers,
  useSemanticQaMutation,
} from '../api/hooks.ts';
import { STATUS_LABEL } from '@lib/kanban/board.ts';
import { labelInList } from '@lib/people/labels.ts';
import {
  appHrefForHit,
  blockedReason,
  canSearch,
  describeKind,
  excerpt,
  filterScopeNote,
  groupByKind,
  moreNote,
} from '@lib/search/view.ts';
import { describeTime } from '@lib/chat/view.ts';
import { teamDateOf } from '@lib/time/calendar.ts';
import { describeLoadFailure, isImeComposing } from '@lib/ui/load.ts';

type KindFilter = 'all' | 'task' | 'meeting' | 'utterance' | 'chat';

export default function Search() {
  const params = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const rawProjectId = Number(params['projectId']);
  const validProjectId =
    Number.isInteger(rawProjectId) && rawProjectId > 0 ? rawProjectId : undefined;

  const urlQ = searchParams.get('q') ?? '';
  const urlAssignee = searchParams.get('assignee') ?? '';
  const urlStatus = searchParams.get('status') ?? '';

  const [query, setQuery] = useState(urlQ);
  const [assignee, setAssignee] = useState(urlAssignee);
  const [taskStatus, setTaskStatus] = useState(urlStatus);
  const [kindFilter, setKindFilter] = useState<KindFilter>('all');
  const [submitted, setSubmitted] = useState<{ q: string; assignee: string; status: string } | null>(
    () =>
      canSearch(urlQ, { assignee: urlAssignee, status: urlStatus })
        ? { q: urlQ.trim(), assignee: urlAssignee, status: urlStatus }
        : null,
  );
  const inputRef = useRef<HTMLInputElement | null>(null);

  const [qaInput, setQaInput] = useState('');
  const qaMutation = useSemanticQaMutation(validProjectId);
  const qaAbortRef = useRef<AbortController | null>(null);
  const lastQaQuestionRef = useRef('');

  useEffect(() => {
    setQuery(urlQ);
    setAssignee(urlAssignee);
    setTaskStatus(urlStatus);
    setKindFilter('all');
    if (canSearch(urlQ, { assignee: urlAssignee, status: urlStatus })) {
      setSubmitted({ q: urlQ.trim(), assignee: urlAssignee, status: urlStatus });
    } else {
      setSubmitted(null);
    }
  }, [validProjectId, urlQ, urlAssignee, urlStatus]);

  // FE-002: 프로젝트 전환 시 이전 프로젝트의 AI Q&A 입력과 답변을 완전히 초기화한다.
  useEffect(() => {
    qaAbortRef.current?.abort();
    qaAbortRef.current = null;
    setQaInput('');
    lastQaQuestionRef.current = '';
    qaMutation.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [validProjectId]);

  useEffect(() => () => qaAbortRef.current?.abort(), []);

  useEffect(() => {
    const onSlash = (e: KeyboardEvent) => {
      if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey || isImeComposing(e)) return;
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName;
      if (
        tag === 'INPUT' ||
        tag === 'TEXTAREA' ||
        tag === 'SELECT' ||
        target?.isContentEditable ||
        document.querySelector(
          '[data-state="open"][aria-modal="true"], .dc-cmdk, .dc-modal, .dialog, .dc-call-shell:not([hidden])',
        ) !== null
      ) {
        return;
      }
      e.preventDefault();
      inputRef.current?.focus();
    };
    window.addEventListener('keydown', onSlash);
    return () => window.removeEventListener('keydown', onSlash);
  }, []);

  const membersQuery = useMembers(validProjectId);
  const members = membersQuery.data ?? [];

  const runQa = (questionText: string) => {
    const trimmed = questionText.trim();
    if (!trimmed || qaMutation.isPending) return;
    qaAbortRef.current?.abort();
    const ctrl = new AbortController();
    qaAbortRef.current = ctrl;
    lastQaQuestionRef.current = trimmed;
    qaMutation.reset();
    qaMutation.mutate({ question: trimmed, top_k: 5, signal: ctrl.signal });
  };

  const formatSec = (sec: number): string => {
    const safe = Math.max(0, Math.floor(sec));
    const m = Math.floor(safe / 60);
    const s = safe % 60;
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  };

  const searchQuery = useFilteredProjectSearch(validProjectId, submitted);
  const chatQuery = useChatMessageSearch(
    validProjectId,
    submitted !== null ? submitted.q : '',
  );

  const filters = { assignee, status: taskStatus };
  const allowed = canSearch(query, filters);
  const why = blockedReason(query, filters);

  const hits = useMemo(
    () => (searchQuery.data ?? []).filter((h) => h.kind !== 'github'),
    [searchQuery.data],
  );
  const groups = useMemo(() => groupByKind(hits), [hits]);
  const chatHits = useMemo(() => {
    if (submitted === null || !canSearch(submitted.q, null)) return [];
    return chatQuery.data ?? [];
  }, [chatQuery.data, submitted]);

  const visibleGroups = useMemo(() => {
    if (kindFilter === 'chat') return [];
    if (kindFilter === 'all') return groups;
    return groups.filter((g) => g.kind === kindFilter);
  }, [groups, kindFilter]);
  const visibleChatHits = kindFilter === 'all' || kindFilter === 'chat' ? chatHits : [];

  const asked = submitted?.q ?? '';
  const askedFilters = submitted ? { assignee: submitted.assignee, status: submitted.status } : null;
  const baseScopeNote = askedFilters ? filterScopeNote(askedFilters, groups) : null;
  const hasTaskFilters =
    askedFilters !== null && (askedFilters.assignee !== '' || askedFilters.status !== '');
  const scopeNote =
    baseScopeNote !== null
      ? chatHits.length > 0 && hasTaskFilters
        ? `${baseScopeNote} 채팅 결과에는 담당자·상태 조건이 적용되지 않습니다.`
        : baseScopeNote
      : hasTaskFilters && chatHits.length > 0
        ? '담당자·상태 조건은 업무에만 적용됩니다 — 채팅 결과는 검색어 기준으로 함께 표시합니다.'
        : null;

  const isFetching = searchQuery.isFetching || chatQuery.isFetching;
  const cannotLoad =
    validProjectId === undefined
      ? describeLoadFailure('프로젝트', 404)
      : searchQuery.error != null
        ? describeLoadFailure('검색 결과', statusOf(searchQuery.error))
        : chatQuery.error != null
          ? describeLoadFailure('채팅 검색 결과', statusOf(chatQuery.error))
          : membersQuery.error != null && statusOf(membersQuery.error) !== null
            ? describeLoadFailure('팀원 목록', statusOf(membersQuery.error))
            : null;

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!allowed) {
      inputRef.current?.focus();
      return;
    }
    const nextParams = { q: query.trim(), assignee, status: taskStatus };
    setSubmitted(nextParams);
    const sp = new URLSearchParams();
    if (nextParams.q !== '') sp.set('q', nextParams.q);
    if (nextParams.assignee !== '') sp.set('assignee', nextParams.assignee);
    if (nextParams.status !== '') sp.set('status', nextParams.status);
    setSearchParams(sp, { replace: true });
  };

  const resetAll = () => {
    setQuery('');
    setAssignee('');
    setTaskStatus('');
    setKindFilter('all');
    setSubmitted(null);
    setSearchParams(new URLSearchParams(), { replace: true });
    inputRef.current?.focus();
  };

  const chatTruncatedNote = moreNote(chatHits.length, 50);

  return (
    <AppShell
      title="통합 검색"
      projectId={validProjectId}
      meta={
        submitted !== null && !isFetching && cannotLoad === null ? (
          <span className="meta-chip">
            결과 <strong className="num">{hits.length + chatHits.length}</strong>건
          </span>
        ) : undefined
      }
    >
      <div className="panes">
        <section className="pane">
          <div className="pane__head">
            <h2 className="pane__title">업무 · 회의 · 회의 내용 · 채팅 찾기</h2>
            <span className="t12 muted">이 프로젝트 안에서만 찾습니다 (/ 키로 입력창 이동)</span>
          </div>
          <div className="pane__body">
            <form className="tf-search-form" noValidate onSubmit={handleSubmit}>
              <div className="tf-search-form__main">
                <label className="field" style={{ flex: '2 1 240px', margin: 0 }}>
                  <span className="field__label">찾을 말</span>
                  <input
                    ref={inputRef}
                    id="search-q"
                    type="search"
                    className="input"
                    placeholder="두 글자 이상 입력해 주세요"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                  />
                </label>
                <div className="field" style={{ flex: '1 1 160px', margin: 0 }}>
                  <label className="field__label" htmlFor="search-assignee">
                    업무 담당자
                  </label>
                  <Picker
                    id="search-assignee"
                    value={assignee === '' ? null : assignee}
                    onChange={(v) => setAssignee(v ?? '')}
                    options={members.map((m) => ({
                      value: String(m.user_id),
                      label: labelInList(m, members),
                    }))}
                    emptyLabel="누구든"
                    ariaLabel="업무 담당자"
                  />
                </div>
                <div className="field" style={{ flex: '1 1 150px', margin: 0 }}>
                  <label className="field__label" htmlFor="search-status">
                    업무 상태
                  </label>
                  <Picker
                    id="search-status"
                    value={taskStatus === '' ? null : taskStatus}
                    onChange={(v) => setTaskStatus(v ?? '')}
                    options={Object.entries(STATUS_LABEL).map(([val, label]) => ({
                      value: val,
                      label,
                    }))}
                    emptyLabel="아무 상태"
                    ariaLabel="업무 상태"
                  />
                </div>
                <div className="tf-row-actions" style={{ alignSelf: 'flex-end' }}>
                  <button
                    type="submit"
                    className={`btn btn--primary${!allowed ? ' btn--unmet' : ''}`}
                    aria-disabled={!allowed}
                    aria-describedby={why !== null ? 'search-why' : undefined}
                  >
                    찾기
                  </button>
                  {(query !== '' || assignee !== '' || taskStatus !== '' || submitted !== null) && (
                    <button type="button" className="btn btn--ghost" onClick={resetAll}>
                      초기화
                    </button>
                  )}
                </div>
              </div>
              {why !== null && (
                <p id="search-why" className="t12 muted" role="status" style={{ margin: 'var(--sp-2) 0 0' }}>
                  {why}
                </p>
              )}
            </form>

            {validProjectId !== undefined && (
              <section className="ai-qa-card" aria-label="회의 AI 질문">
                <form
                  className="ai-qa-card__form"
                  onSubmit={(e) => {
                    e.preventDefault();
                    runQa(qaInput);
                  }}
                >
                  <span className="ai-qa-card__badge">회의 AI 질문</span>
                  <input
                    type="text"
                    className="input ai-qa-card__input"
                    aria-label="회의 내용 질문"
                    placeholder="예: 로그인 인증 방식 왜 바꿨지?"
                    value={qaInput}
                    onChange={(e) => setQaInput(e.target.value)}
                  />
                  <button
                    type="submit"
                    className="btn btn--primary btn--sm"
                    disabled={!qaInput.trim() || qaMutation.isPending}
                  >
                    {qaMutation.isPending ? '답변 찾는 중…' : '질문하기'}
                  </button>
                  {qaMutation.isPending && (
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => {
                        qaAbortRef.current?.abort();
                        qaAbortRef.current = null;
                        qaMutation.reset();
                      }}
                    >
                      취소
                    </button>
                  )}
                  {(qaMutation.data || qaMutation.isError) && !qaMutation.isPending && (
                    <button
                      type="button"
                      className="btn btn--ghost btn--sm"
                      onClick={() => {
                        setQaInput('');
                        qaMutation.reset();
                      }}
                    >
                      지우기
                    </button>
                  )}
                </form>

                {/* A11Y-003: 상시 마운트된 role="alert" 컨테이너 */}
                <div role="alert" aria-live="assertive">
                  {qaMutation.isError &&
                    !(qaMutation.error instanceof DOMException && qaMutation.error.name === 'AbortError') && (
                      <div className="ai-qa-card__error" style={{ marginTop: '8px' }}>
                        <span className="t12 muted">
                          회의 근거를 조회하지 못했습니다. 잠시 후 다시 시도해 주세요.
                        </span>{' '}
                        {lastQaQuestionRef.current && (
                          <button
                            type="button"
                            className="btn btn--ghost btn--sm"
                            onClick={() => runQa(lastQaQuestionRef.current)}
                          >
                            다시 시도
                          </button>
                        )}
                      </div>
                    )}
                </div>

                {qaMutation.data && (
                  <div className="ai-qa-card__result">
                    <p className="visually-hidden" role="status">
                      {qaMutation.data.citations.length > 0
                        ? `관련 근거 ${qaMutation.data.citations.length}건을 찾았습니다.`
                        : '관련 근거를 찾지 못했습니다.'}
                    </p>
                    <p className="ai-qa-card__answer">{qaMutation.data.answer}</p>
                    {qaMutation.data.citations.length > 0 && (
                      <ul className="ai-qa-card__citations">
                        {qaMutation.data.citations.map((c) => (
                          <li key={`${c.meeting_id ?? 0}-${c.utterance_id}`} className="ai-qa-card__cite">
                            <span className="ai-qa-card__cite-meta">
                              <strong>{c.speaker}</strong> · {c.meeting_title}
                              <span className="num"> · {formatSec(c.start_sec)}</span>
                              <span className="num"> · 관련도 {Math.round(c.similarity * 100)}%</span>
                            </span>
                            <span className="ai-qa-card__cite-text">“{c.text}”</span>
                            {c.meeting_id !== null && (
                              <Link
                                to={`/meeting/${c.meeting_id}/review?utterance=${c.utterance_id}&t=${Math.floor(c.start_sec)}`}
                                className="btn btn--ghost btn--sm"
                              >
                                근거 보기
                              </Link>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </section>
            )}

            {cannotLoad !== null ? (
              <Problem>
                <span>{cannotLoad}</span>{' '}
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => {
                    void searchQuery.refetch();
                    void chatQuery.refetch();
                    void membersQuery.refetch();
                  }}
                >
                  다시 시도
                </button>
              </Problem>
            ) : submitted === null ? (
              qaMutation.data ? null : (
                <div className="empty">
                  <p style={{ margin: '0 0 6px', fontWeight: 600 }}>찾을 말을 넣거나 업무 조건을 골라 검색하세요</p>
                  <p className="t12 muted" style={{ margin: 0 }}>
                    회의 발언과 팀 채팅은 두 글자 이상 검색어로 찾으며, 담당자·상태 조건은 칸반 업무에 적용됩니다.
                  </p>
                </div>
              )
            ) : isFetching ? (
              <p className="t13 muted" role="status">프로젝트 자료를 찾는 중입니다…</p>
            ) : hits.length === 0 && chatHits.length === 0 ? (
              <div className="empty">
                <p style={{ margin: '0 0 6px', fontWeight: 600 }}>찾는 것이 없습니다</p>
                <p className="t12 muted" style={{ margin: '0 0 4px' }}>
                  이 프로젝트 안에서만 찾습니다 — 다른 팀 자료는 나오지 않습니다.
                </p>
                <p className="t12 faint" style={{ margin: 0 }}>
                  다른 검색어로 찾거나, 업무 담당자·상태만으로 찾아보세요.
                </p>
              </div>
            ) : (
              <div className="tf-search-results">
                <div
                  className="kboard-filters"
                  style={{ padding: 0, borderBottom: 0, background: 'transparent' }}
                  role="group"
                  aria-label="결과 종류 필터"
                >
                  {(
                    [
                      { id: 'all', label: `전체 (${hits.length + chatHits.length})` },
                      ...groups.map((g) => ({
                        id: g.kind as KindFilter,
                        label: `${describeKind(g.kind)} (${g.hits.length})`,
                      })),
                      ...(chatHits.length > 0
                        ? [{ id: 'chat' as const, label: `팀 채팅 (${chatHits.length})` }]
                        : []),
                    ] as Array<{ id: KindFilter; label: string }>
                  ).map((chip) => (
                    <button
                      key={chip.id}
                      type="button"
                      className={`kboard-filter-chip${kindFilter === chip.id ? ' is-active' : ''}`}
                      aria-pressed={kindFilter === chip.id}
                      onClick={() => setKindFilter(chip.id)}
                    >
                      {chip.label}
                    </button>
                  ))}
                </div>

                {scopeNote !== null && (
                  <p className="t12 muted tf-search-scope" role="status">
                    {scopeNote}
                  </p>
                )}

                {visibleGroups.map((group) => {
                  const truncated = moreNote(group.hits.length);
                  return (
                    <section key={group.kind} className="tf-search-group">
                      <div className="tf-search-group__head">
                        <h3 className="sec__title" style={{ margin: 0 }}>
                          {describeKind(group.kind)}{' '}
                          <span className="num muted">({group.hits.length})</span>
                        </h3>
                        {truncated !== null && <span className="t12 muted">{truncated}</span>}
                      </div>
                      <ul className="tf-search-hits">
                        {group.hits.map((hit, i) => {
                          const target =
                            validProjectId !== undefined ? appHrefForHit(hit, validProjectId) : null;
                          const hitDate = hit.at ? teamDateOf(hit.at) : null;
                          return (
                            <li key={`${group.kind}-${hit.task_id ?? hit.meeting_id ?? i}-${i}`} className="tf-search-hit">
                              <div className="tf-search-hit__top">
                                {target !== null ? (
                                  <Link to={target} className="tf-search-hit__title">
                                    {hit.title}
                                  </Link>
                                ) : (
                                  <span className="tf-search-hit__title">{hit.title}</span>
                                )}
                                {hit.status !== null && (
                                  <span className="tf-notice-kind">{hit.status}</span>
                                )}
                                {hit.who !== null && <span className="t12 muted">{hit.who}</span>}
                                {hitDate !== null && <span className="t12 faint num">{hitDate}</span>}
                              </div>
                              {hit.body !== '' && (
                                <p className="t13 muted tf-search-hit__body">
                                  {excerpt(hit.body, asked)}
                                </p>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    </section>
                  );
                })}

                {visibleChatHits.length > 0 && validProjectId !== undefined && (
                  <section className="tf-search-group">
                    <div className="tf-search-group__head">
                      <h3 className="sec__title" style={{ margin: 0 }}>
                        팀 채팅 대화 <span className="num muted">({visibleChatHits.length})</span>
                      </h3>
                      {chatTruncatedNote !== null && (
                        <span className="t12 muted">{chatTruncatedNote}</span>
                      )}
                    </div>
                    <ul className="tf-search-hits">
                      {visibleChatHits.map((hit) => (
                        <li key={hit.message.id} className="tf-search-hit">
                          <div className="tf-search-hit__top">
                            <Link
                              to={`/project/${validProjectId}/chat?channel=${hit.channel_id}`}
                              className="tf-search-hit__title"
                            >
                              #{hit.channel_name} · {hit.message.author_name}
                            </Link>
                            <span className="t12 faint num">
                              {teamDateOf(hit.message.created_at) ?? ''} {describeTime(hit.message.created_at)}
                            </span>
                          </div>
                          <p className="t13 muted tf-search-hit__body">
                            {excerpt(hit.message.body, asked)}
                          </p>
                        </li>
                      ))}
                    </ul>
                  </section>
                )}
              </div>
            )}
          </div>
        </section>
      </div>
    </AppShell>
  );
}
