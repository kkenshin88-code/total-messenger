# total-messenger

카카오톡(Iris)과 텔레그램(Business 연결 봇)을 한 화면에서 쓰는 1인용 로컬 통합 메신저 허브.
전체 설계는 명세서 v2를 따른다: https://claude.ai/artifact/5Vg7UYJZXsDF37rTnkwzAL
폴더 안내는 @README.md 참조.

## 범위
- 카카오톡(Iris)과 텔레그램만 구현한다. 잔디·슬랙 등 다른 메신저, RBAC, 다중 사용자는 넣지 않는다.
- Mock 모드가 기본값이다. Docker·에뮬레이터·실제 토큰 없이도 전 기능이 동작해야 한다.

## 명령 (모두 uv로 실행, Python은 `.python-version`의 3.15)
- 환경 준비: `uv sync`
- 의존성 추가: `uv add <패키지>`, 개발용은 `uv add --dev <패키지>`
- 테스트: `uv run pytest -q`
- 린트·포맷: `uv run ruff check .`, `uv run ruff format .`
- 의존성 점검: `uv run pip-audit --skip-editable`
- 서버 실행: `uv run python -m total_messenger` → http://127.0.0.1:8787/market/chat
- 보안 하한 버전은 `tests/test_environment.py`가 지킨다. 하한을 바꾸면 이 파일과 `pyproject.toml`을 같이 고친다.

## 코드 규칙
- Python 3.13 이상, Starlette ≥ 1.11.0, python-multipart ≥ 0.0.35.
- DB는 표준 `sqlite3`로 SQL을 직접 쓴다. ORM을 쓰지 않는다. 모든 시간은 UTC epoch 밀리초 INTEGER.
- 쓰기는 `INSERT ... ON CONFLICT`로 멱등하게 한다. 중복 방지는 DB UNIQUE 제약으로 강제한다.
- 플랫폼별 코드는 `src/total_messenger/connectors/` 안에만 둔다. 서비스 계층은 플랫폼 이름을 모른다.
- 외부 HTTP 호출은 httpx, `follow_redirects=False`.

## 절대 하지 말 것
- `data/`의 DB·토큰 금고, `.env` 파일을 읽거나 출력하지 않는다.
- 토큰·시크릿을 로그, 예외 메시지, 테스트 fixture에 남기지 않는다.
- 서버를 `0.0.0.0`에 바인딩하지 않는다. 항상 `127.0.0.1`.
