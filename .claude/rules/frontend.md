---
paths:
  - "src/total_messenger/web/**"
---

# 프론트엔드 규칙 (4구역 웹 UI)

- Strict CSP(`script-src 'self'`)를 지킨다. 인라인 스크립트·인라인 이벤트·인라인 스타일·외부 CDN을 쓰지 않는다.
- HTML 문자열을 대입하지 않는다(`innerHTML` 금지). `document.createElement`와 `textContent`만 쓴다.
- 실시간 갱신은 `EventSource`(SSE `/api/chat/stream`)로 받는다. 재연결 때는 `Last-Event-ID`에 의존한다.
- 한글 IME 조합 중에는 Enter로 전송하지 않는다: `ev.isComposing || ev.keyCode === 229`.
- 메시지 발신 요청에는 항상 새 `client_ref`(UUID)를 붙인다.
- 빌드 도구 없이 동작해야 한다. 변경 후 `node --check`로 문법을 확인한다.
