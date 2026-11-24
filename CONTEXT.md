# 프로젝트 개요: 성남시 6세 이상 공공 교육 브리핑 에이전트

## 1. 목표
- 성남시 전체 도서관 및 공공기관(배움숲, 시립도서관 등)에서 제공하는 **만 6세 이상 참여 가능 교육/강좌**를 매일 정해진 시간에 자동 수집·요약해 카카오톡('나와의 채팅')으로 발송.
- 내 PC가 꺼져 있어도 동작하도록 **GitHub Actions + Gemini API + 카카오톡 REST API** 구조로 운영.

## 2. 현재까지 완료된 작업
- 카카오 디벨로퍼스 앱 생성 및 설정 완료 (`카카오 로그인 ON`, `Redirect URI: http://localhost:8000/callback`, `talk_message` 동의항목 활성화).
- `ACCESS_TOKEN` 및 `REFRESH_TOKEN` 발급 완료.

## 3. 남은 작업 및 필요한 파일 구조
- `agent.py`: 성남시 배움숲/도서관 수집 → Gemini API 요약 → 카카오 토큰 자동 갱신 및 발송
- `seen_posts.json`: 이미 안내한 강좌 중복 방지 기록 (`[]`)
- `.github/workflows/daily_briefing.yml`: 매일 KST 오전 8시(UTC 23:00) 자동 실행 스케줄
- GitHub Private 저장소 생성 후 Secrets(`GEMINI_API_KEY`, `KAKAO_REST_API_KEY`, `KAKAO_ACCESS_TOKEN`, `KAKAO_REFRESH_TOKEN`) 등록