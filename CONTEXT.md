# 프로젝트 개요: 성남시 6~8세 / 11~13세 공공 교육 브리핑 에이전트

## 1. 목표
- 성남시 배움숲, 유스센터 전체(판교·서현·정자·야탑·중원·수정·양지·은행), 육아종합지원센터(부모자녀체험·어린이극장·요리쿡/목공놀이), 시립도서관 전체(어린이도서관 포함), 생태학습원(판교·맹산·에코성남·은행식물원), 박물관, 문화예술교육센터, 성남아트센터, 한국잡월드 등에서 사전 신청 가능한 수업을 **6~8세 / 11~13세 트랙**으로 수집·요약해 매일 카카오톡으로 발송하고, **공유용 웹페이지(GitHub Pages)** 로 자동 게시.
- 내 PC가 꺼져 있어도 동작하도록 **GitHub Actions + Gemini API + 카카오톡 REST API + GitHub Pages** 구조로 운영.

## 2. 현재 파일 구조
- `agent.py`: Python 표준 라이브러리 기반 수집·요약·웹페이지 생성·카카오톡 발송 메인 스크립트
  - 기본 Gemini 모델: `gemini-3.5-flash-lite` (폴백 모델 지원)
  - 1차 Gemini 필터링과 2차 Gemini 웹 검색(Google Search Grounding) 예외 분리 (무료 등급 429 방지를 위해 2차 웹 검색은 기본 비활성화 `ENABLE_GEMINI_WEB_SEARCH=false`, `--web-search` 또는 환경변수로 활성화 가능)
  - 구형 `.go.kr`/`.or.kr` SSL/TLS 호환(`@SECLEVEL=1`) 지원 및 유스센터 8개소 강좌 REST API(`scrape_snyouth_lectures`)·공지사항, 육아종합지원센터(`sneducare.or.kr` 부모교육·행사/요리쿡·목공놀이), 생태원·박물관·성남아트센터 직접 수집 경로 운영
  - **상세페이지 통합 검증(`_inspect_detail_page_info` / `filter_expired_courses`)**: 접수기간 만료·운영기간 종료·이미 개강한 개방형(`~ 마감 시`) 강좌·정원 마감(대기접수)·성인/영아 전용 강좌를 제외하고, 상세페이지 실제 모집 대상(학년·연령)에 맞춰 `target` 및 `age_group`(`6~8세` / `11~13세` / `전체`) 자동 교정 (`update_web_briefing` 실행 시 기존 아카이브 항목도 재검증)
  - **URL 정규화 및 카카오톡 버튼 리다이렉트**: `_normalize_course_url()`로 육아종합지원센터(`?seq=...`)·성남아트센터(`?edu_crs_mng_sn=...`)의 불필요한 빈 쿼리를 정리하고, `docs/go.html` 화이트리스트 리다이렉트를 통해 카카오 디벨로퍼스 Web 도메인 1개(`https://jootang82-arch.github.io`) 등록만으로 모든 기관의 '신청 바로가기' 버튼 이동 지원
  - **공유용 웹페이지 생성(`update_web_briefing`)**: 실행 시 `docs/index.html`, `docs/courses.json`, `docs/go.html`, `docs/.nojekyll` 자동 갱신 (오늘 신규 + 최근 45일 이내 신청 가능·예정 누적 수업, 만료 항목 자동 제거, **`🟢 현재 신청중` / `📅 신청 예정(접수 전)` 섹션·상태 필터 분리** 및 `6~8세`/`11~13세`/`전체` 탭·검색·공유 버튼 지원)
  - **카카오톡 단일 요약 메시지 발송(`format_briefing_messages`)**: 강좌별 개별 메시지 다건 발송 대신, 오늘 신규 건수(신청중·예정), 연령별 분포, 대표 강좌 미리보기(최대 2건), **웹페이지 링크(`WEB_BRIEFING_URL`)** 및 `웹 브리핑 보기` 버튼을 담은 **단일 요약 메시지 1건**(200자 이내 자동 조절)만 발송
  - 발송 기본값: 나 + 친구 동시 발송 (`KAKAO_SEND_MODE` 기본값 `both`, 친구 조회 실패 시 `me`로 자동 폴백, 웹페이지 공유 링크 포함, Actions 로그에서 친구 닉네임·UUID 마스킹)
  - CLI 옵션: `--dry-run`, `--ignore-seen`, `--send-empty`, `--build-web`, `--web-search`, `--to (me|friends|both)` 등 지원
- `docs/`: GitHub Pages 정적 웹 브리핑 출력 디렉토리 (`index.html`, `courses.json`, `.nojekyll`)
  - 공개 예정 URL: `https://jootang82-arch.github.io/seongnam-edu-briefing/`
- `seen_posts.json`: 이미 안내한 강좌 중복 방지 기록 (Actions 실행 후 `docs/`와 함께 자동 커밋 `[skip ci]`)
- `.github/workflows/daily_briefing.yml`: 외부 크론(`cron-job.org`) 및 수동 테스트용 `workflow_dispatch` 트리거(`send_empty`(기본 `true`), `dry_run`, `send_to`, `ignore_seen`), `ENABLE_GEMINI_WEB_SEARCH`(기본 `false`) 및 `WEB_BRIEFING_URL` 자동 주입, `seen_posts.json`/`docs/` 자동 커밋 및 `actions/deploy-pages@v4` 자동 배포 (GitHub 자체 `schedule` 크론의 5~6시간 지연·누락 회피를 위해 `schedule` 제거)
- `GEMINI.md`: Antigravity 자동 로드 규칙 (`CONTEXT.md` 자동 포함 및 작업 후 최신화 지침)
- 로컬 전용(`.gitignore` 제외): `get_token.py`, `test_send_msg.py`

## 3. 완료된 작업
- 카카오 디벨로퍼스 앱 생성·설정 및 토큰(`ACCESS_TOKEN`, `REFRESH_TOKEN`) 발급 완료.
- `agent.py` 구현 및 성남시 교육 브리핑 자동화 배포 완료 (`main` 브랜치).
- 나 + 친구 동시 발송 기본값 적용 및 기본 Gemini 모델 `gemini-3.5-flash-lite` 변경 완료.
- 11~13세 수업 매칭 강화 및 `ignore_seen` 테스트 옵션 추가 완료.
- GitHub Actions 스케줄러(`.github/workflows/daily_briefing.yml`) 및 자동 커밋 파이프라인 구성 완료.
- `GEMINI.md` 생성 및 `CONTEXT.md` 자동 로드/최신화 규칙 적용 완료.
- **2026-11-28 전송 누락/지연 및 기간 만료 개선 완료**:
  - Gemini 1차 필터링과 2차 웹 검색 예외 분리(429 발생 시 1차 결과 유실 버그 수정).
  - 공공기관 구형 TLS(`@SECLEVEL=1`) 호환 추가 및 생태원·박물관·청소년청년재단·성남아트센터 수집 URL 보강, 네비게이션 메뉴 블록 오탐 제거.
  - 신청기간이 지났거나 마감된 항목 자동 제외 로직(텍스트 + 상세페이지 검증) 추가.
  - `SEND_EMPTY_BRIEFING` 기본값 `true` 변경 및 `cron` 비정각(`37 22 * * *`, KST 07:37) 조정.
- **2026-11-28 GitHub Pages 공유용 웹페이지 자동 생성·배포 구현 완료**:
  - `agent.py`에 `docs/index.html`, `docs/courses.json`, `docs/.nojekyll` 자동 생성·아카이브 갱신 기능 추가.
  - 카카오톡 메시지에 공유용 웹페이지 링크(`WEB_BRIEFING_URL`) 포함 및 Actions 로그 친구 닉네임·UUID 마스킹 적용.
  - 저장소 Public 전환 및 `https://jootang82-arch.github.io/seongnam-edu-briefing/` 배포 확인.
  - `daily_briefing.yml`에 `actions/configure-pages@v5` + `actions/upload-pages-artifact@v3` + `actions/deploy-pages@v4` 자동 배포 잡 추가(`GITHUB_TOKEN` 푸시 시 브랜치 빌드 미트리거 문제 해결).
- **2026-11-29 정시 발송(외부 크론 대응) 및 무료 등급 429 경고 정리 완료**:
  - GitHub Actions `schedule` 크론이 매일 5.5~6.5시간 지연·누락되는 문제를 확인하고, `daily_briefing.yml`에서 `schedule` 제거(`cron-job.org` → `workflow_dispatch` API 호출 방식 전환 및 `204 No Content` / `daily-briefing`·`deploy-pages` 전 단계 성공 검증).
  - Gemini 무료 등급에서 Google Search Grounding 한도가 0이라 매번 6개 모델에서 `HTTP 429`가 발생하던 2차 웹 검색을 기본 비활성화(`ENABLE_GEMINI_WEB_SEARCH=false`, `--web-search` 옵션 제공).
- **2026-11-29 유스센터(8개소) 및 성남시 육아종합지원센터 수집 추가 완료**:
  - 성남시청소년청년재단 강좌 REST API(`snyouth.or.kr/rest/lecture/list`, 초등·유아·중등 접수중/준비중) 전용 수집기 `scrape_snyouth_lectures()` 추가 및 8개 유스센터(판교·서현·정자·야탑·중원·수정·양지·은행)·재단 공지사항 연동(첨부 미리보기 링크 오탈락 수정).
  - 성남시 육아종합지원센터(`sneducare.or.kr`) 부모교육·행사(어린이극장·부모자녀체험) 및 요리쿡·목공놀이 목록 수집 추가(마감 행·`[영아]`·보육교직원 교육 제외).
- **2026-11-29 상세페이지 실제 모집 나이 교정 및 만료/개강/정원마감 필터 강화 완료**:
  - `판교어린이도서관 겨울 미디어교실` 등 목록 제목(`어린이도서관`) 때문에 6~8세로 오분류되던 문제를 해결하기 위해 상세페이지 본문에서 실제 모집 대상(학년·연령·출생연도)을 파싱해 `target`과 `age_group`을 자동 교정(`초등학생 3~6학년` → `11~13세`)하고, 성인/직장인(`퇴근 후`, `기타(전체)` 등)·0~5세 영아 전용·전시 안내(`exhibition`) 제외.
  - 개방형(`~ 마감 시`) 강좌의 수업 종료일·개강일 경과(예: 11/28 종료, 11/24 개강), 정원 마감(`20명/총20명`), 접수 개시 30일 경과 공고를 제외하고 `update_web_briefing()`에서 기존 아카이브(`docs/courses.json`)도 매 실행 시 상세페이지 재검증하도록 보강.
- **2026-11-29 카카오톡 링크 수정(`docs/go.html`·URL 정규화) 및 `전체` 연령 트랙 추가 완료**:
  - `sneducare.or.kr`의 빈 쿼리(`conditional=&keyword=&`) 및 `snart.or.kr`의 `&search=...`를 제거하는 `_normalize_course_url()` 추가.
  - 카카오톡 '신청 바로가기' 버튼의 미등록 도메인 치환 문제를 해결하기 위해 허용된 성남시 공공기관 도메인만 검증·이동하는 `docs/go.html` 리다이렉트 생성 및 버튼 링크 연결.
  - 초등 전학년(1~6학년), 어린이·가족 전체 등 두 연령대 모두 참여 가능한 수업을 **`전체`** 트랙(카톡 `👨‍👩‍👧‍👦 [전체 추천]` / 웹페이지 `👨‍👩‍👧‍👦 전체` 탭·배지)으로 표시하도록 추가.
- **2026-11-29 신청 예정(접수 전) 강좌 포함 및 신청중/신청예정 분리 완료**:
  - `_determine_apply_status()` 및 상세페이지 접수 시작일 추출을 통해 `접수중`과 `접수예정`(신청기간 이전)을 자동 판별하고 매일 자동 전환되도록 구현.
  - 웹페이지(`docs/index.html`)에 `🟢 현재 신청 중` / `📅 신청 예정 · 접수 전`(D-day 배지·시작일 빠른 순 정렬) 섹션 분리 및 상태 필터 탭 추가, 카카오톡 메시지도 `🟢 [신청중 · ...]` / `📅 [신청예정 D-N · ...]` 그룹으로 분리 발송하도록 개선.
- **2026-11-29 동일 기관 유사·회차 중복 제거 및 `전체연령` 표시 강화 완료**:
  - `_is_similar_course()` 및 회차 제거(`_strip_round_markers`)로 같은 기관의 1·2회차·제목 변형 중복 강좌(예: `꿀잼어린이극장 팥죽할멈과 호랑이` vs `전래국악 인형극 팥죽할멈과 호랑이`) 자동 병합 제거.
  - `기타 (전체)`·초등 전학년 등 대상이 전체인 강좌는 제목 앞 **`[전체연령]`**, 배지/탭 **`👨‍👩‍👧‍👦 전체연령`**, 카톡 헤더 **`전체연령`** 으로 일관 표시(`VR로 만드는 2027 새해 영상 카드` 포함) 및 기존 아카이브(`docs/courses.json`) 정리.
- **2026-11-29 카카오톡 단일 요약 메시지 전환 완료**:
  - `format_briefing_messages()`를 강좌별 다건 발송에서 **웹페이지 링크(`WEB_BRIEFING_URL`)와 `웹 브리핑 보기` 버튼을 포함한 단일 요약 메시지 1건**만 발송하도록 변경 (신규 건수·신청중/예정·연령별 분포·대표 강좌 미리보기·웹 누적 건수 포함, 200자 제한 내 웹 링크 미절단 보장).

## 4. 향후 확인 / 남은 작업
- 카카오 디벨로퍼스 **내 애플리케이션 → 플랫폼 → Web 사이트 도메인**에 `https://jootang82-arch.github.io` 등록 (등록 완료 시 모든 기관의 카카오톡 '신청 바로가기' 버튼이 `docs/go.html`을 거쳐 정확한 페이지로 바로 이동).
- `cron-job.org` 크론잡 저장 완료 확인 및 내일 KST 08:00 정시 카톡 수신 모니터링.
