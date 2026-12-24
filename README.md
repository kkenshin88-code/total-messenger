# total-messenger

카카오톡(Iris)과 텔레그램(Business 연결 봇)을 한 화면에서 쓰는 1인용 로컬 통합 메신저 허브.

- 명세서 v2: https://claude.ai/artifact/5Vg7UYJZXsDF37rTnkwzAL
- 실행 주소: http://127.0.0.1:8787/market/chat

## 폴더 구조

```text
total-messenger/
├── CLAUDE.md                 Claude Code 프로젝트 지침 (커밋)
├── CLAUDE.local.md           개인 지침 (만들면 Git 제외)
├── .claude/
│   ├── settings.json         권한 설정: data/, backups/, .env 읽기 금지 (커밋)
│   ├── settings.local.json   개인 설정 (Git 제외)
│   └── rules/                경로별 규칙: security.md, frontend.md
├── pyproject.toml            의존성과 도구 설정
├── src/total_messenger/      허브 서버 코드 (Starlette)
│   ├── connectors/           플랫폼 커넥터 (kakao_iris, telegram_business, mock)
│   └── web/                  4구역 웹 UI (순수 DOM)
├── tests/                    pytest
│   └── fixtures/iris/        개인정보를 치환한 웹훅 페이로드
├── scripts/                  에뮬레이터 기동, 작업 스케줄러 등록, 백업
├── docs/                     복구 절차 등 운영 문서
├── data/                     대화 DB, 토큰 금고 (실행 중 생성, Git 제외)
├── logs/                     로그 (Git 제외)
└── backups/                  일일 백업 (Git 제외)
```
