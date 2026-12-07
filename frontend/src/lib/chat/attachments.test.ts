import { strictEqual } from 'node:assert/strict';
import { describe, it } from 'node:test';

import {
  MAX_FILE_BYTES,
  MAX_IMAGE_BYTES,
  attachmentDownloadUrl,
  attachmentProblem,
  formatFileSize,
  isImageAttachment,
} from './attachments.ts';

describe('채팅 첨부 파일 판단 (CHAT-006·007)', () => {
  it('허용된 이미지와 문서 파일은 통과시킨다', () => {
    strictEqual(attachmentProblem({ name: 'mockup.png', size: 1024 }), null);
    strictEqual(attachmentProblem({ name: 'spec.pdf', size: 2048 }), null);
    strictEqual(attachmentProblem({ name: 'notes.md', size: 512 }), null);
  });

  it('SVG·HTML·실행 파일과 용량 초과는 거절한다', () => {
    strictEqual(attachmentProblem({ name: 'xss.svg', size: 200 }) !== null, true);
    strictEqual(attachmentProblem({ name: 'page.html', size: 200 }) !== null, true);
    strictEqual(attachmentProblem({ name: 'empty.png', size: 0 }) !== null, true);
    strictEqual(attachmentProblem({ name: 'big.png', size: MAX_IMAGE_BYTES + 1 }) !== null, true);
    strictEqual(attachmentProblem({ name: 'huge.pdf', size: MAX_FILE_BYTES + 1 }) !== null, true);
  });

  it('크기 표시와 다운로드 주소를 만든다', () => {
    strictEqual(formatFileSize(500), '500B');
    strictEqual(formatFileSize(2048), '2.0KB');
    strictEqual(formatFileSize(2 * 1024 * 1024), '2.0MB');
    strictEqual(
      attachmentDownloadUrl('https://teamflow-ai.stream/', {
        id: 7,
        kind: 'image',
        filename: 'a.png',
        mime_type: 'image/png',
        size_bytes: 120,
        url: '/api/attachments/7',
      }),
      'https://teamflow-ai.stream/api/attachments/7',
    );
    strictEqual(
      isImageAttachment({
        id: 7,
        kind: 'image',
        filename: 'a.png',
        mime_type: 'image/png',
        size_bytes: 120,
        url: '/api/attachments/7',
      }),
      true,
    );
  });

  it('위험한 스킴·프로토콜 상대 경로·제어문자 다운로드 URL 은 안전한 기본 경로로 폴백한다', () => {
    for (const badUrl of [
      '//evil.example/a.png',
      '/\\evil.example/a.png',
      'https://evil.example/a.png',
      'javascript:alert(1)',
      '/api/attachments/7\r\nX-Inject:1',
    ]) {
      strictEqual(
        attachmentDownloadUrl('https://teamflow-ai.stream', {
          id: 7,
          kind: 'file',
          filename: 'a.pdf',
          mime_type: 'application/pdf',
          size_bytes: 120,
          url: badUrl,
        }),
        'https://teamflow-ai.stream/api/attachments/7',
        badUrl,
      );
    }
  });
});
