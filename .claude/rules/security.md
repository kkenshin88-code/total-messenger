---
paths:
  - "src/total_messenger/**/*.py"
---

# 보안 규칙 (서버 코드)

- Host·Origin 검사는 요청 본문을 읽기 전, ASGI 미들웨어에서 끝낸다. Host가 `127.0.0.1:8787` 또는 `localhost:8787`이 아니면 421.
- 요청 본문 크기는 파싱 전에 제한한다: 전체 210MB, 파일당 20MB, 첨부 최대 10개.
- Iris 웹훅은 `X-Iris-Signature`(HMAC-SHA256, timestamp + body)와 `X-Iris-Timestamp`를 검증한다. 5분 넘은 요청은 거부한다.
- Iris `/query`로 보내는 SQL은 코드에 상수로 정의한 쿼리 ID만 허용한다. 사용자 입력은 바인드 파라미터로만.
- 첨부 응답에는 항상 `Content-Disposition: attachment`와 `X-Content-Type-Options: nosniff`를 붙인다.
- 실행 가능한 확장자(.exe .msi .lnk .url .hta .js .vbs .ps1 .bat .cmd .scr .iso .img .vhd)는 저장 이름 끝에 `.blocked`를 붙인다.
- 발신 전 PII 검사(주민등록번호, 외국인등록번호, Luhn 통과 카드번호)에 걸리면 422.
- 토큰 패턴 `\d+:[A-Za-z0-9_-]{30,}`은 로그 기록 전에 `***`로 가린다.
