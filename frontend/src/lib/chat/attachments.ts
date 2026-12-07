/**
 * 채팅 이미지·파일 첨부 판단 (요구사항 정의서 §7 `CHAT-006·007`).
 *
 * 크기 상한은 `backend/teamflow/chat/attachments.py` 와 짝이며
 * `test_repo_integrity.py` 가 두 벌이 갈라지지 않는지 검사합니다.
 */

export const MAX_IMAGE_BYTES = 4 * 1024 * 1024;
export const MAX_FILE_BYTES = 4 * 1024 * 1024;

export interface ChatAttachment {
  id: number;
  kind: 'image' | 'file' | string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  url: string;
}

const IMAGE_EXTENSIONS = new Set(['.png', '.jpg', '.jpeg', '.webp', '.gif']);
const FILE_EXTENSIONS = new Set([
  '.pdf',
  '.zip',
  '.docx',
  '.xlsx',
  '.pptx',
  '.txt',
  '.md',
  '.csv',
  '.json',
]);

function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.');
  if (dot <= 0) return '';
  return name.slice(dot).toLowerCase();
}

export function attachmentProblem(file: { name: string; size: number; type?: string }): string | null {
  if (file.size <= 0) return '빈 파일은 올릴 수 없습니다';
  const ext = extensionOf(file.name);
  const isImage = IMAGE_EXTENSIONS.has(ext);
  const isFile = FILE_EXTENSIONS.has(ext);
  if (!isImage && !isFile) {
    return 'PNG·JPEG·WebP·GIF 이미지 또는 PDF·ZIP·문서·텍스트 파일만 올릴 수 있습니다';
  }
  if (isImage && file.size > MAX_IMAGE_BYTES) {
    return `이미지는 ${MAX_IMAGE_BYTES / (1024 * 1024)}MB까지 올릴 수 있습니다`;
  }
  if (file.size > MAX_FILE_BYTES) {
    return `파일은 ${MAX_FILE_BYTES / (1024 * 1024)}MB까지 올릴 수 있습니다`;
  }
  return null;
}

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

export function isImageAttachment(att: ChatAttachment): boolean {
  return att.kind === 'image';
}

export function attachmentDownloadUrl(apiBase: string, att: ChatAttachment): string {
  const base = apiBase.replace(/\/$/, '');
  const fallback = `/api/attachments/${att.id}`;
  const raw = att.url;
  // 제어문자·백슬래시·프로토콜 상대경로(`//`)를 거부해 오리진 이탈을 차단한다.
  if (
    !raw.startsWith('/') ||
    raw.startsWith('//') ||
    /[\u0000-\u001f\u007f\\]/.test(raw)
  ) {
    return `${base}${fallback}`;
  }
  try {
    const resolved = new URL(raw, 'https://teamflow.invalid');
    if (resolved.origin !== 'https://teamflow.invalid') {
      return `${base}${fallback}`;
    }
  } catch {
    return `${base}${fallback}`;
  }
  return `${base}${raw}`;
}
