# total-messenger
카카오톡과 텔레그램 대화를 한 화면에서 읽고 보내는 1인용 로컬 통합 메신저 허브. 카카오톡은 Android 에뮬레이터 위 Iris 브리지로, 텔레그램은 공식 Business 연결 봇으로 연동합니다. Python·Starlette·SQLite(WAL) 백엔드와 순수 DOM 4구역 웹 UI, SSE 실시간 갱신으로 구성되며, 모든 서비스는 127.0.0.1에만 바인딩됩니다. 토큰은 AES-256-GCM과 Windows DPAPI로 암호화하고, 웹훅은 HMAC 서명으로 검증합니다. Docker나 실제 토큰 없이도 Mock 모드로 전 기능을 시연할 수 있습니다. 카카오톡 연동이 끊겨도 텔레그램은 계속 동작합니다.
