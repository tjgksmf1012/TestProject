// 서버와의 유일한 통로. 화면 코드는 fetch 를 직접 부르지 않습니다.
// 세션은 쿠키(same-origin)로 흐릅니다 — 토큰을 어디에도 저장하지 않습니다.

import { detailText } from '@lib/http/detail.ts';

export class ApiError extends Error {
  status: number;
  detail: string;
  /** 서버가 JSON `detail` 로 직접 준 메시지(없으면 `null`). */
  serverDetail: string | null;

  constructor(status: number, detail: string, serverDetail: string | null = null) {
    super(detail);
    this.status = status;
    this.detail = detail;
    this.serverDetail = serverDetail;
  }
}

/** 실패에서 상태 코드만 꺼냅니다. `null` 은 **서버에 못 닿은 것**입니다. */
export function statusOf(error: unknown): number | null {
  return error instanceof ApiError ? (error.status === 0 ? null : error.status) : null;
}

/** 서버가 사람에게 쓴 문장. 없으면 `null`. */
export function detailOf(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  return error.serverDetail ?? error.detail;
}

/** 화면의 실패 문구가 서버 설명을 버리지 않도록 한 곳에서 읽습니다. */
export function apiFailureText(error: unknown): string {
  return error instanceof ApiError ? error.detail : '처리하지 못했습니다. 연결을 확인하고 다시 시도해 주세요';
}

async function parseFailure(res: Response): Promise<ApiError> {
  const fallback = `요청이 실패했습니다 (HTTP ${res.status}).`;
  try {
    const data: unknown = await res.json();
    const resolved = detailText(data, '');
    if (resolved !== '') {
      return new ApiError(res.status, resolved, resolved);
    }
  } catch {
    // 본문이 JSON 이 아니면 상태 코드 문구를 그대로 씁니다.
  }
  return new ApiError(res.status, fallback, null);
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const init: RequestInit = {
    method,
    credentials: 'same-origin',
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    signal,
  };
  if (body !== undefined) init.body = JSON.stringify(body);

  let res: Response;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
      throw err;
    }
    throw new ApiError(0, '서버에 연결하지 못했습니다. 네트워크를 확인한 뒤 다시 시도하세요.');
  }
  if (!res.ok) {
    throw await parseFailure(res);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

async function upload<T>(
  path: string,
  file: Blob,
  headers: Record<string, string> = {},
): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: file,
    });
  } catch {
    throw new ApiError(0, '서버에 연결하지 못했습니다. 네트워크를 확인한 뒤 다시 시도하세요.');
  }
  if (!res.ok) {
    throw await parseFailure(res);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export const api = {
  get: <T>(path: string, signal?: AbortSignal) => request<T>('GET', path, undefined, signal),
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, body),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, body),
  put: <T>(path: string, body?: unknown) => request<T>('PUT', path, body),
  del: <T>(path: string) => request<T>('DELETE', path),
  upload,
};
