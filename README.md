# HookFlow — SaaS 웹사이트 풀 세트

상품·리뷰 URL 하나를 넣으면 **채널별 바이럴 훅 10개 + 25초 UGC 대본 + B-roll 가이드 + 경쟁사 불만 매트릭스**를 만들어 주는 영문 B2B/크리에이터 SaaS 랜딩 페이지입니다.  
단일 정적 파일(`index.html`)로, 외부 CDN·폰트·이미지 요청 없이 Vercel · Cloudflare Pages · Netlify에 그대로 배포할 수 있습니다.

---

## 1. 파일 구조

```
saas/hookflow-web/
├── index.html        # 전체 사이트 (HTML + CSS + JS + 8개 언어 번역 데이터 인라인)
├── app.py            # Flask 백엔드 — URL 분석 + 정적 페이지 서빙 + 베타 대기자 API
├── channel_l10n.py   # 채널별 문구 번역 데이터
├── requirements.txt  # Flask · requests · gunicorn
├── Procfile          # Render/Heroku 계열 시작 명령 (gunicorn app:app)
├── render.yaml       # Render 원클릭 배포 설정 (무료 플랜 · /healthz 체크)
├── waitlist.json     # (런타임에 생성) 2주 무료 베타 클릭 카운트 + 대기자 이메일
└── README.md         # 배포 · 도메인 · 커스터마이즈 가이드 (이 문서)
```

- **단독 실행**: `index.html` 하나만 있으면 로컬 파일로도 완전히 동작합니다(백엔드가 없으면 내장 데모 생성기로 자동 폴백).
- **외부 의존 없음**: 내장 SVG 아이콘 스프라이트, 시스템 폰트 스택(`Pretendard` → OS 기본 폰트), 인라인 JSON 번역.
- **미니앱 규격 준수**: `<html data-wide>`, `env(safe-area-inset-bottom)` 패딩, `navigator.clipboard` 미사용(구형 `execCommand('copy')` + 실패 시 수동 선택 안내), `alert/confirm/prompt` 미사용.

### 로컬 미리보기

```bash
cd saas/hookflow-web
pip install -r requirements.txt
PORT=5000 python3 app.py          # http://localhost:5000 (프론트 + API 동시 서빙)
# 또는 정적 파일만: python3 -m http.server 8080
```

또는 `index.html`을 브라우저로 바로 열어도 됩니다.

---

## 2. 1분 배포 방법

### ✅ Render (프론트 + API + 대기자 저장 한 번에, 권장)

1. [render.com](https://render.com) → **New → Blueprint** 에서 이 저장소를 연결하면 루트의 `render.yaml`이 `hookflow-web` 웹 서비스를 자동 생성합니다.  
   (또는 **New → Web Service** → Runtime: Python 3 → Build Command `pip install -r requirements.txt` → Start Command `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 30` → Health Check Path `/healthz`)
2. 환경변수(선택): `ANTHROPIC_API_KEY`(Claude API — 설정 시 우선 사용), `ANTHROPIC_MODEL`(기본 `claude-haiku-4-5-20251001`), `OPENAI_API_KEY`(대체용, 없어도 규칙 기반 폴백으로 정상 동작), `BETA_MODE=1`(기본값), `WAITLIST_FILE`(기본 `./waitlist.json`), `DAILY_IP_LIMIT`(IP당 24시간 실제 AI 생성 횟수 제한, 기본 `5` · `0`이면 해제), `PERMANENT_LOG_WEBHOOK`(구글 시트 영구 저장·지메일 알림 웹훅 — Google Apps Script 웹앱 URL + `?k=<key>`).
3. Deploy → `https://<service>.onrender.com` 발급. `/` 에서 사이트, `/api/*` 에서 API가 같은 도메인으로 동작합니다.

> **중요 · 무료 인스턴스의 파일 시스템은 재배포·재시작 시 초기화됩니다.** `waitlist.json`은 2주 테스트 동안 주기적으로 내려받아 백업하세요: `https://<service>.onrender.com/api/waitlist` (카운트만 확인) · 대시보드 Shell에서 `cat waitlist.json`.  
> 이메일 원본까지 남기려면 Render **Disk**(유료)를 마운트하고 `WAITLIST_FILE=/data/waitlist.json`을 설정하거나, 테스트 종료 전에 파일을 내려받으면 됩니다.
>
> **영구 저장 + 실시간 지메일 알림 (`PERMANENT_LOG_WEBHOOK`)**: `wndhks95@gmail.com` 구글 드라이브의 스프레드시트 **[HookFlow 대기자·사용로그](https://docs.google.com/spreadsheets/d/1oqyI3QCPrVTxeXPcwpKGkTAYogPvwRCMIpXHAqnXSTk/edit)** 에 바인딩된 Apps Script 프로젝트 `HookFlow 로그 웹훅`의 웹앱(`/exec?k=<key>`)을 이 환경변수에 넣으면, `POST /api/waitlist`(가입·클릭)와 `POST /api/analyze-url` 성공 시마다 백그라운드 스레드(`timeout=5`초)로 전송되어 재시작에도 남습니다.
> - `Waitlist` 탭: 일시(KST)·이메일·플랜·주기·언어·구분(added/updated)·순번 **＋ `MailApp.sendEmail('wndhks95@gmail.com', …)`로 즉시 지메일 알림**
> - `Usage` 탭: 일시(KST)·상품 URL·채널·언어·모드(`live`/`cache`/`fallback`)·URL 출처·AI 모델·추출 캐시 여부
> - `Clicks` 탭: 일시(KST)·플랜·주기·언어 (대기 모달 플랜 클릭 카운트)
> - Apps Script `doGet`(같은 `?k=<key>`): `op=setup`(탭·헤더 정리) · `op=peek&n=5`(최근 행) · `op=trim&w=..&u=..&c=..`(테스트 행 정리) · 기본은 행 수 상태 JSON.

### ✅ Vercel / Cloudflare Pages (정적 프론트만, 백엔드 없이)

정적 파일만 올리면 사이트·데모는 그대로 동작하지만, **대기자 이메일 저장(`POST /api/waitlist`)과 실제 URL 분석은 동작하지 않습니다**(내장 데모로 폴백). 베타 수요 측정이 목적이면 위 Render 방식을 쓰세요. 정적 호스팅과 API를 분리할 때는 `index.html`의 `window.HF_API_BASE = 'https://<render-service>.onrender.com'`(또는 `<meta name="hf-api-base" content="...">`)를 넣으면 대기자 제출이 해당 API로 전송됩니다(서버에 CORS 허용 헤더 포함).

### ✅ Vercel (가장 빠름)

**A. CLI 방식 (1분)**

```bash
cd saas/hookflow-web
npx vercel --prod
# 안내에 따라 로그인 → 프로젝트 이름 입력 → 배포 완료 (https://<project>.vercel.app)
```

**B. 대시보드 방식**

1. [vercel.com/new](https://vercel.com/new) → **Add New… → Project**
2. `saas/hookflow-web` 폴더를 드래그하거나 Git 저장소를 연결
3. Framework Preset: **Other**, Build Command: 비움, Output Directory: `.` (또는 루트)
4. **Deploy** 클릭 → 몇 초 뒤 URL 발급

### ✅ Cloudflare Pages

**A. Direct Upload (폴더 드래그, 1분)**

1. Cloudflare 대시보드 → **Workers & Pages → Create → Pages → Upload assets**
2. 프로젝트 이름 입력 → `index.html`이 들어 있는 `hookflow-web` 폴더를 통째로 드래그
3. **Deploy site** → `https://<project>.pages.dev` 발급

**B. Wrangler CLI**

```bash
cd saas/hookflow-web
npx wrangler pages deploy . --project-name=hookflow
```

### ✅ Netlify (보너스)

[app.netlify.com/drop](https://app.netlify.com/drop) 에 `hookflow-web` 폴더를 드래그하면 끝납니다.

> 세 플랫폼 모두 정적 파일만 올리면 되므로 빌드 설정 · 환경변수가 필요 없습니다. 이후 `index.html`을 수정하면 재배포만 하면 됩니다.

---

## 3. 커스텀 도메인 연결 가이드

### Vercel

1. 프로젝트 → **Settings → Domains → Add** → 예: `hookflow.app` / `www.hookflow.app` 입력
2. 도메인 등록기관(가비아·후이즈·Cloudflare Registrar·Namecheap 등) DNS 관리에서 레코드 추가:
   - 루트 도메인(`hookflow.app`): **A** → `76.76.21.21`
   - `www`: **CNAME** → `cname.vercel-dns.com`
   - (또는 네임서버를 `ns1.vercel-dns.com` / `ns2.vercel-dns.com`으로 변경)
3. Vercel Domains 화면에서 상태가 **Valid Configuration**이 되면 HTTPS 인증서 자동 발급(보통 수분 내).

### Cloudflare Pages

1. 프로젝트 → **Custom domains → Set up a custom domain** → 예: `hookflow.app` 입력
2. 도메인이 같은 Cloudflare 계정에 있으면 **자동 CNAME 생성** + SSL 자동 발급
3. 외부 등록기관이면 DNS에 **CNAME** `hookflow.app` → `<project>.pages.dev` 추가(루트 도메인은 CNAME flattening 지원 등록기관 사용 권장, 또는 Cloudflare 네임서버로 이전)

### 확인

```bash
dig +short hookflow.app
curl -I https://hookflow.app
```

DNS 전파는 보통 몇 분~최대 24시간입니다.

---

## 4. 구현된 기능 요약

### 디자인 톤
- **딥 블랙 럭셔리 다크 SaaS**(Linear / Vercel / Raycast 톤): 배경 `#07080A`, 카드 `#111318` / `#161920`, 헤어라인 보더 `rgba(255,255,255,.08)`, 상단 은은한 글로우, 타이트한 타이포그래피(`letter-spacing -0.03em`, 세리프 이탤릭 강조).
- 형광 연두 `#A6FF1A`는 **핵심 클릭 버튼**(Try Free · Generate Hooks · Unlock All 10 Hooks · 요금제 CTA · 모달 주요 버튼)과 **중요 배지**(Free preview · Most Popular · Save 20% · 크레딧 번개 아이콘)에만 절제해서 사용.
- 라이트 모드 강제 전환 없음(다크 고정), iPhone 노치·홈 인디케이터 대응(`env(safe-area-inset-bottom)`).

### 페이지 구성
1. **상단 내비게이션** — HookFlow 로고, Features / How it works / Pricing / FAQ, 크레딧·등급 배지(데스크톱), 언어 선택기(`🇺🇸 EN ▾`), Try Free CTA, 모바일 햄버거 메뉴.
2. **히어로 + 라이브 체험기**
   - 헤드라인: *Turn Any Product URL Into High-Converting TikTok & Reels Hooks in 10 Seconds.*
   - URL 입력창 + 예시 칩(Shopify Skincare / Amazon Supplement / TikTok Gadget) + `Generate Hooks`.
   - 실행 시 4단계 로딩 시퀀스 → 결과 렌더링.
   - **Hook #1 · #2 무료 공개**(영문 원문 + 선택 언어 번역 쌍, B-roll 가이드, Visual cue, 채널 포맷 키트 4종).
   - **훅 #03–#10 · 25초 전체 UGC 대본 · 경쟁사 불만 매트릭스**는 블러 + 페이드 잠금 처리, `Unlock All 10 Hooks · $29/mo` 버튼(연간 토글 시 `$23/mo`로 연동).
   - 결과 헤더에 `Output · <언어> + English` 출력 언어 배지, Hook strength 미터.
3. **Features 벤토 그리드** — 채널·포맷 태그 훅 10개, 경쟁사 불만 매트릭스, 25초 UGC 대본 타임라인, B-roll 가이드, 8개 언어(RTL 포함), Weekly Competitor Watch.
4. **How it works 3단계** — Paste URL → AI extracts 1–3★ pain points & winning formats → Shoot-ready briefs for every channel.
5. **소셜 프루프 & 비교** — 기존 수작업 3시간 vs HookFlow 10초(타임 바), 6개 지표 스트립, 크리에이터·셀러 후기 6장(YouTube 리뷰어 · TikTok Shop 셀러 · UGC 크리에이터 · Amazon FBA · Threads 라이터 · Shopify 브랜드).
6. **요금제** — Monthly / Annual 토글.
   - **Free $0**: 3 product URLs / month · **2 unlocked hooks per URL** · B-roll + Channel Format Kit · 8개 출력 언어.
   - **Growth $29/mo** (Most Popular): 50 URLs/mo · All 10 hooks · 25s scripts · Pain-Point Matrix · Weekly Competitor Watch.
   - **Scale $79/mo**: Unlimited URLs · 5 team seats · CSV/Notion export · Priority support.
   - **연간 20% OFF**: Growth `$23/mo` — 원래 `$29` 취소선 · `Billed annually: $276/yr` · `was $348/yr` 취소선 · `You save $72/yr (20% off)` / Scale `$63/mo` — `$79` 취소선 · `Billed annually: $756/yr` · `was $948/yr` 취소선 · `You save $192/yr (20% off)`. 모바일에서도 한눈에 보이도록 카드 안에 배치.
   - 하단 유의사항 + **환불 불가 안내**: *Non-refundable once any credit is used — please test with the 3 free credits first.*
7. **FAQ 아코디언 10문항** — 지원 URL, 채널, 8개 언어, 불만 분석 원리, Free 범위(3 URLs · 2 hooks), 촬영, **환불 정책**, 크레딧 규칙, 해지·변경, 데이터 접근 범위.
8. **CTA 밴드 + 푸터** — 데모/약관 고지.

### 크레딧 · 등급 배지 (실동작)
- **Free / Growth**: 형광 연두 번개(SVG) + 남은 크레딧 숫자. Free `3 / 3 left`, Growth `50 / 50 left`.
- **Scale**: 다이아몬드(SVG) + `∞ Unlimited` + `Active · Until <날짜>` (현재 결제 주기 기준 — 월간이면 +1개월, 연간이면 +1년, 예: Jan 22, 2027 / Dec 22, 2027). 언어 변경 시 해당 로케일 날짜 형식으로 표시.
- 노출 위치: 헤더(데스크톱) · 라이브 데모 바 · 요금제 카드 3장.
- **Generate Hooks를 누를 때마다 실제 크레딧 -1** (예시 칩·푸터 데모 버튼 포함, `localStorage`에 저장). 0이 되면 생성이 막히고 업그레이드 모달이 열립니다.
- 데모 결제 성공 시: Growth → 50/50 크레딧 + 잠금 해제, Scale → ∞ Unlimited + 만료일 배지. **Reset demo** 버튼으로 Free(3/3, 잠금) 상태로 되돌릴 수 있습니다.
- 크레딧 규칙: `1 credit = 1 URL generation`.

### 다국어 (8개 언어)
- 기본 **English**, 상단 우측 **국기+코드 버튼 하나**(`🇺🇸 EN ▾`) → 컴팩트 드롭다운:
  `🇺🇸 English` · `🇰🇷 한국어` · `🇯🇵 日本語` · `🇨🇳 中文` · `🇸🇦 العربية` · `🇪🇸 Español` · `🇫🇷 Français` · `🇩🇪 Deutsch`
- 언어를 바꾸면 **헤드라인 · CTA · 기능 · 요금제 · FAQ · 모달 · 푸터** 전체 UI와 **라이브 체험기 훅 출력**(Hook #1/#2, B-roll, 채널 포맷 키트, 훅 8개, 25초 대본, 불만 매트릭스, 불만 태그)이 즉시 전환됩니다.
- Hook #1·#2 번역 박스: English UI에서는 **한국어 번역**, 그 외 언어에서는 **English original**을 병기.
- **العربية** 선택 시 `<html dir="rtl">` 자동 전환 + 아랍어 자간 보정, 번역 박스는 `dir="ltr"`.
- 선택 언어는 `localStorage`(`hf.lang`)에 저장됩니다.

### 라이브 데모 데이터
- 예시 3종(스킨케어 · 영양제 · 가젯) + 임의 URL용 제네릭 템플릿(도메인/슬러그에서 브랜드·제품명 추출).
- 모든 데이터는 데모용 샘플이며, 결과 · 지표 · 후기 · 결제는 시뮬레이션임을 푸터와 요금제 하단에 명시.
- 15초 이상 지연되지 않는 1.6초 로딩 시뮬레이션(스피너 + 단계별 체크 + 진행 바).

---

## 5. 커스터마이즈 가이드

`index.html` 하나만 수정하면 됩니다.

| 바꾸고 싶은 것 | 위치 |
| --- | --- |
| 색 · 라운드 · 폰트 | `<style>` 상단 `:root` 변수 (`--lime:#A6FF1A`, `--bg`, `--card`, `--max` 등) |
| 요금 · 크레딧 한도 | `#app-js`의 `PLANS` (`monthly`, `annualPerMonth`, `annualTotal`) 와 `PLAN_LIMITS` (`free:3, growth:50, scale:Infinity`) |
| 연간 할인 문구 | 각 언어 `tpl.bill_annual` / `tpl.save_annual`, 요금제 카드의 `data-*` 대신 JS가 `syncCycleUI()`로 갱신 |
| 데모 결과 데이터 | `<script type="application/json" id="hf-i18n">` 내 `demos.<언어>.<skincare|supplement|gadget|generic>` |
| UI 번역 문구 | 같은 JSON의 `<언어>.ui` (영문 원문 키 → 번역), `html`(리치 HTML), `tpl`(동적 문구, `{n}` 등 플레이스홀더 유지) |
| 예시 URL · 제품 정보 | `#app-js`의 `DEMO_META` |
| 실제 결제 연결 | `#app-js`의 `openCheckout()` / `finishOrder()`에서 Stripe Payment Links·Lemon Squeezy 등으로 리다이렉트하도록 교체하고, 모달·성공 문구의 "simulated" 안내 제거 |
| 베타 대기 문구 (8개 언어) | `#app-js`의 `WL_I18N` (모달 `#waitlistModal` 내부 문구) |
| 베타 종료·대기자 데이터 | 서버 `waitlist.json` (뒤 `GET /api/waitlist`로 집계 확인) · `BETA_MODE=0`으로 끄기 |

### 실제 결제로 전환할 때 체크리스트
1. 베타 모드 종료: 유료 CTA의 `openWaitlist(pk)` 호출을 실제 결제 링크(Stripe Payment Links 등)로 교체하고, `openCheckout()`의 시뮬레이션 제거.
2. 로그인/계정 연동 후 `PLAN_LIMITS`와 크레딧 차감을 서버에서 관리.
3. 요금제 하단·모달·FAQ의 **환불 불가 안내** 문구 유지(8개 언어 모두 `Non-refundable once any credit is used…` 키로 존재).
4. 통계(11.8M · 2.4M · 38% · 후기)는 샘플이므로 실제 데이터·실제 후기로 교체하거나 `*Sample metrics` 고지를 유지.
5. 도메인 연결 후 Google Search Console / OG 이미지(`og:image`) 추가.

### 번역 원본 소스(선택)
작업 공간의 `scratch/hf-i18n/`에 언어별 JSON(`locales/*.json`), JS 원본(`app.js`), 병합 스크립트(`build.py`)가 있습니다. 단, 그 `app.js`는 2026-12-22 시점의 구버전(채널 확장·베타 대기 모달 이전)이라 지금 `build.py`를 그대로 실행하면 최신 `index.html`을 덮어씁니다. 현재 `index.html`을 직접 편집하세요.

---

## 6. 미니앱(피클 앱) 호환 메모

- 단일 HTML 파일 + 내부 완결(외부 요청 0)이라 `mini-app create saas/hookflow-web/index.html`로 바로 등록 가능합니다(등록은 메인 에이전트가 진행).
- 아이폰 세이프 에어리어: 푸터 · 모바일 고정 CTA · 모달 하단 패딩에 `env(safe-area-inset-bottom)` 적용.
- 클립보드: `navigator.clipboard` 미사용, `document.execCommand('copy')` 실패 시 "텍스트를 선택해 직접 복사" 안내.
- 시스템 다이얼로그(`alert/confirm/prompt`) 미사용, 모든 확인 UI는 모달/아코디언/인라인 메시지로 구현.

---

## 7. 검증 노트

- `index.html` 내 `#hf-i18n` JSON 파싱 · 8개 언어 구조 검증 통과 (공통 85개 동적 문구 + 10개 리치 HTML + 4개 데모 데이터셋의 배열 길이/필드 검사, 플레이스홀더 일치 확인).
- 페이지 JS 문법 검사(Node) 통과, DOM 스텁 스모크 테스트 96회(8개 언어 × 4개 데모 URL × 3개 요금 상태) 통과, 인터랙션 플로우 테스트 11개 항목 통과(크레딧 차감/차단, 언어 전환·RTL, 연간 요금 표시, Growth/Scale/Free 결제 모달 → 잠금 해제, Reset demo).

---

## 8. 백엔드 (`app.py`) — 실제 URL 분석

`index.html`과 같은 폴더의 `app.py`는 Flask 앱(`app`)으로, 미니앱(피클 앱)에서 `fetch("api/...")` 호출을 받아 동작합니다. Flask · requests · 파이썬 표준 라이브러리만 사용합니다.

### 엔드포인트

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/` · `/index.html` | `index.html` 서빙 (Render 등 단일 서비스 배포용; Vercel/Cloudflare 정적 배포와 병행 가능) |
| GET | `/healthz` | `{"ok": true}` — 호스팅 헬스 체크 (Render `healthCheckPath`) |
| GET | `/api/load` | 고정 JSON `{"ok": true, "live_backend": true, ..., "channels": [...], "openai_configured": bool, "anthropic_configured": bool, "ai_provider": "anthropic\|openai\|fallback-rules", "beta_mode": bool, "waitlist_file": true, "permanent_log_configured": bool, "daily_ip_limit": N, "rate_limit_window_seconds": 86400}` (타임스탬프·랜덤값 없음 · 웹훅 URL은 노출하지 않음) |
| GET | `/api/stats` | 현재 서버 세션 누적 카운터 JSON: `analyze_total`, `analyze_by_mode`(`live`/`cache`/`fallback`), `analyze_ai`, `analyze_ai_fallback`, `waitlist_signups`, `waitlist_clicks`, `waitlist_clicks_by_plan`, `session_waitlist_signups`, `session_waitlist_clicks`, `permanent_log_configured`, `permanent_log_sent`, `permanent_log_failed`, `session_started_at`, `uptime_seconds`. 분석 카운터는 세션 메모리(재시작 시 초기화), 대기자 수는 `waitlist.json` 기준(영구 사본은 구글 시트) |
| POST | `/api/analyze-url` | 요청 `{"url": "...", "lang": "en\|ko\|ja\|zh\|ar\|es\|fr\|de", "channel": "all\|reels\|tiktok\|shorts\|threads\|shopping\|amazon\|tiktok_shop\|x", "prompt": "선택 · 최대 400자"}` (모두 선택, 기본 `en`/`all`) → 10개 훅·25초 UGC 대본·경쟁사 불만 매트릭스를 요청 언어·채널에 맞춰 생성. **IP당 24시간 무료 AI 생성 `DAILY_IP_LIMIT`회(기본 5) 초과 시 HTTP 429 + `{"ok": false, "error": "rate_limit", "message": "...", "limit": 5, "used": 5, "retry_after": 초}`** 를 반환하고 Claude/OpenAI를 호출하지 않음 |
| POST | `/api/contact` | 요청 `{"name", "email", "topic", "message"}` → 유효성 검증 후 접수 번호 `HF-YYYYMMDD-XXXX`와 `support_email` 반환 (오류 시 400 + `fields`) |
| GET | `/api/waitlist` | 베타 집계만 반환: `{"ok": true, "beta_mode": true, "signup_count": N, "clicks": {"growth": n, "scale": n, "free": n, "undecided": n, "total": n}}` (이메일은 노출하지 않음) |
| POST | `/api/waitlist` | 요청 `{"event": "click\|signup", "plan": "growth\|scale\|free\|undecided", "email": "...", "cycle": "monthly\|annual", "lang": "en|..."}` → `waitlist.json`에 기록 + (설정 시) `PERMANENT_LOG_WEBHOOK`으로 비동기 전송(가입 시 구글 시트 기록 및 지메일 알림). `click`은 플랜 클릭 카운트만 증가, `signup`은 이메일·플랜·시각(UTC ISO)을 저장(같은 이메일은 중복 없이 갱신)하고 대기 순번(`position`)을 반환. 잘못된 이메일은 400 + `fields.email` |

- **영구 로그 웹훅(비동기)**: `PERMANENT_LOG_WEBHOOK`이 설정되어 있으면 `POST /api/waitlist`(signup/click)와 `POST /api/analyze-url` 성공 응답 직전에 `_permanent_log()`가 백그라운드 스레드로 `requests.post(url, json=payload, timeout=5)`를 보냅니다(응답 지연·실패 없음, 결과는 `/api/stats`의 `permanent_log_sent`/`permanent_log_failed`로 확인). payload: `waitlist_signup`(ts·email·plan·cycle·lang·status·position) · `waitlist_click`(ts·plan·cycle·lang) · `analyze_url`(ts·url·channel·lang·mode·url_source·ai_model·cached). `mode`는 추출 캐시 히트=`cache`, 새로 읽은 실제 페이지=`live`, URL 슬러그 폴백=`fallback`.

- **채널 선택 (9개)**: `all`은 통합 버전(기본값, 기존 10개 혼합 세트), `reels` 인스타 릴스(저장·공유/비주얼), `tiktok` 1–2초 직관 UGC, `shorts` 유튜브 쇼츠(궁금증·결론 예고), `amazon` 아마존 상세페이지/A+ 카피(상단 헤드라인·불만 반박 불릿·비교 포인트·별점 방어), `tiktok_shop` 틱톡샵 쇼퍼블 영상(장바구니 태그 클릭·실시간 품절/할인 FOMO·3초 데모 → 체크아웃), `shopping`=**Shopify · Store**(자사몰 · 쿠팡/네이버 상세페이지: 히어로 헤드라인·혜택 불릿·비교표·리뷰 증거·재고 안내), `threads` 텍스트 훅, `x` X(트위터) 타래 1번 트윗·뜨거운 감자·북마크 리스트. 기존 `Shopping Shorts` 대신 `TikTok Shop`·`Shopify · Store`로 정리해 중복을 없앴습니다.
- **칩 라벨**: `All-in-One` / `Instagram Reels` / `TikTok` / `YouTube Shorts` / `Amazon` / `TikTok Shop` / `Shopify · Store` / `Threads` / `X` (한국어: 통합 버전 / 인스타 릴스 / 틱톡 / 유튜브 쇼츠 / 아마존 / 틱톡샵 / 자사몰 · 쿠팡/네이버 / 쓰레드 / X).
- **커스텀 요구사항(`prompt`)**: URL 입력칸 아래 `#customPromptInput`(8개국어 placeholder, `localStorage` `hf.prompt`). 비어 있지 않으면 AI(Claude/OpenAI) 사용 시 최우선 지시(`user_custom_instructions`, priority `highest`)로 전달하고, 규칙 기반 폴백에서는 인식된 톤·강조 지시(반말·세게 후킹·가성비, bold·price 등)에 맞춰 훅 문구를 자연스럽게 바꿉니다(원문 요구사항 꼬리표는 붙이지 않음). AI 캐시 키는 `(url, lang, channel, prompt)`.
- **Claude(Anthropic Messages API) 연동 — 우선 사용**: 환경변수 `ANTHROPIC_API_KEY`가 있으면 `https://api.anthropic.com/v1/messages`(`x-api-key`, `anthropic-version: 2023-06-01`, `model: claude-haiku-4-5-20251001`, `max_tokens: 2048`, `timeout: 12`, 시스템 프롬프트 + `messages:[{role:"user",content:task}]`)로 선택된 언어·채널에 맞는 훅 10개·대본 5비트·불만 매트릭스 4개를 실제 생성해 규칙 기반 스켈레톤에 덮어씁니다. 모델은 `ANTHROPIC_MODEL`로 교체할 수 있습니다. 실패/타임아웃이면 다음 제공자(OpenAI)로, 둘 다 없거나 실패하면 규칙 기반으로 자동 폴백합니다.
- **OpenAI(gpt-4o-mini) 대체 연동**: `ANTHROPIC_API_KEY`가 없고 `OPENAI_API_KEY`만 있으면 `https://api.openai.com/v1/chat/completions`(`model: gpt-4o-mini`, `response_format: {"type": "json_object"}`, `timeout: 8`)로 같은 프롬프트를 보냅니다.
- 응답의 `ai_model`은 `"claude-haiku-4-5-20251001"`/`"gpt-4o-mini"`(실제 AI 생성) 또는 `"fallback-rules"`(규칙 기반)이며, `channel`과 `prompt`도 함께 에코됩니다. API 키는 응답·로그에 절대 노출하지 않습니다.
- 같은 URL·언어·채널·요구사항 결과는 서버 메모리에 캐시되어 언어/채널 전환 시 재수집·재과금을 피합니다.
- **IP당 일일 횟수 제한(폭주 과금 방지)**: `POST /api/analyze-url`은 클라이언트 IP(`X-Forwarded-For` 첫 번째 IP, 없으면 `request.remote_addr`)별로 슬라이딩 24시간 창에서 `DAILY_IP_LIMIT`(환경변수, 기본 `5`, `0`이면 해제)회까지 실제 AI 호출을 허용합니다. 과금이 나가는 실제 AI 호출(캐시 미스 + API 키 설정 상태)만 카운트하며, 캐시 히트·규칙 기반 폴백(키 없음)·URL 검증 오류(400)는 차감하지 않습니다. 한도 초과 시 `429` + `{"error": "rate_limit", "message": "...", "limit": 5, "used": 5, "retry_after": 초}` 와 `Retry-After` 헤더를 반환하고 Claude/OpenAI는 호출하지 않습니다. `GET /healthz`, `GET /api/load`, `GET·POST /api/waitlist`는 제한하지 않습니다. 카운터는 서버 메모리에만 있어 재배포·재시작 시 초기화됩니다.

### 동작

1. `requests.get(url, timeout=5, ...)`로 공개 제품 페이지 HTML을 읽습니다(사설·루프백 IP, localhost 등은 거부 — SSRF 방지). 전체 수집 시간도 6.5초 상한을 둡니다.
2. 추출: 상품명(JSON-LD `Product`/`ProductGroup` → `og:title` → `<h1>` → `<title>`), 브랜드(JSON-LD brand → `og:site_name` → 도메인), 가격(JSON-LD `offers` / `product:price:amount` / `og:price:amount` / 페이지 내 `"price"`), 평점·리뷰 수(`aggregateRating`), 카테고리(`skincare` / `beauty` / `supplement` / `gadget` / `apparel` / `general`), 효능·특징 키워드(예: vitamin C, magnesium glycinate, merino wool…), 플랫폼(Amazon·TikTok Shop·Shopify 등).
3. 봇 차단(403·429·503·캡차)·타임아웃·파킹 페이지 등으로 본문을 못 읽으면 URL 슬러그/도메인 기반으로 깔끔히 폴백하고 응답의 `source`를 `"url_fallback"`으로 내려줍니다. 실제 페이지를 읽으면 `"live_page"`.
4. 응답에는 `meta`(상품 정보), `pack`(기존 `renderResults`와 100% 호환되는 10개 훅·B-roll·채널 키트·대본·매트릭스), `secondary`(영어↔한국어 병기 번역), 그리고 통합 `hooks[10]`(각각 `tag`, `hook`, `trans`, `cue`, `broll`, `kits[4]`)이 들어갑니다.

### 프론트엔드 연결 (`index.html`)

- **2주 무료 베타 모드 (결제 대신 구매의사 측정)**: 유료 플랜 버튼(`Start 7-Day Trial` = Growth, `Choose Scale` = Scale)과 `Unlock All 10 Hooks` 버튼은 가짜 카드 입력 대신 **Beta Early Access** 모달(`#waitlistModal`)을 엽니다. 문구: *“Beta Early Access · 무료 베타 기간입니다. 정식 오픈 알림을 받으실 이메일을 남겨주세요”* (8개 언어).
  - 모달을 열 때마다 `POST api/waitlist` `{event:"click", plan, cycle, lang}`으로 플랜 클릭 카운트를 기록합니다.
  - 이메일을 제출하면 `POST api/waitlist` `{event:"signup", email, plan, cycle, lang}` → `waitlist.json`에 `email`(소문자 정규화) · `plan` · `cycle` · `lang` · `created_at`/`updated_at`(UTC ISO) 저장, 성공 화면에 대기 순번을 보여줍니다. 저장 실패 시 성공으로 속이지 않고 오류 문구와 `support@gethookflow.com` 안내를 보여줍니다.
  - **신규 방문자는 Free 플랜(3회 무료 크레딧)으로 시작**합니다(`localStorage` `hf.plan` 없음 → `free`, `3 / 3 left`). 3회를 모두 쓰면 생성이 막히고 `no_credits` 메시지와 함께 Beta 대기 모달이 열립니다. 기존 미니앱의 저장 state(`localStorage`)는 건드리지 않습니다.
  - 정적 파일만 배포한 경우(`api/waitlist` 응답 없음)에는 모달이 저장 실패 안내를 띄웁니다. 단독 HTML 미리보기에서는 기존 내장 데모 생성기가 그대로 동작합니다.
- `Generate Hooks`·예시 칩·채널 칩 실행 시 `fetch("api/analyze-url", { url, lang, channel, prompt })`를 호출해 실제 추출 결과를 렌더링합니다. 채널 칩을 누르면 `state.channel`에 저장하고 같은 URL를 선택 채널로 즉시 다시 요청해 훅·대본을 갱신합니다. 요구사항 입력을 바꾸면 `state.prompt`를 저장하고 결과가 있으면 같은 채널·새 프롬프트로 다시 요청합니다.
- **로그인/회원가입**: 헤더 우측 `#authBtn`(로그인 시 이메일 배지 `#authEmail` + 로그아웃) → `#authModal` (Google로 계속하기(데모), 이메일/비밀번호 로그인·회원가입 탭, `localStorage` `hf.user`).
- **FAQ 2종**: 요금제 아래 `#faqSection` — 5문항 아코디언(지원 사이트/URL, 무료 체험 후 자동결제 없음, 환불/해지, 상업적 사용, 다국어) + `1:1 문의` 버튼. 아래 `#faq`는 상세 10문항.
- **1:1 문의**: FAQ 하단·푸터 `data-contact` 버튼 → `#contactModal` → `POST api/contact` → 접수 번호 `HF-...` 표시, `support@gethookflow.com` 안내.
- **약관·개인정보**: 푸터 `Terms` / `Privacy` → `#legalModal` (8개국어 `legal` 데이터), `FAQ` → `#faqSection`, `Contact` → 문의 모달.
- 결과 상단에 `Live page analyzed`(실제 페이지 분석) 또는 `URL-based estimate · page blocked`(폴백) 배지가 표시됩니다(`#rhSource`).
- `fetch`가 실패하거나 응답이 없으면(정적 파일 단독 실행, 오프라인 등) 기존 내장 데모 생성기로 조용히 폴백합니다.
- 언어를 바꾸면 현재 표시 중인 URL 결과를 새 언어로 다시 요청해 재렌더링합니다(백엔드 결과가 없으면 내장 데모를 번역 전환).

### 검증 스크립트

- 베타·배포 모드: `python3 scratch/hookflow-beta/test_beta.py` (Flask test client + 실제 `PORT` 서버 기동: `/api/load`·`/`·`/healthz`·`/api/waitlist` 클릭/가입/중복/검증·`waitlist.json` 저장·AI 키 없을 때 폴백·CORS) · `node scratch/hookflow-beta/beta_flow.js` (프론트 DOM 스텁: Free 3회 시작·유료 CTA→대기 모달·클릭/가입 payload·한국어 문구·3회 소진 후 대기 모달)
- 백엔드: `python3 scratch/hf-backend-test/test_app.py` (Flask `app.test_client()` — `/api/load`, 실제 공개 URL 2개, 예시 URL 3개, 8개 언어, 잘못된 URL·SSRF 거부, 결정성 검증)
- 채널·OpenAI: `python3 scratch/hookflow-channel/test_channel.py`
- Anthropic(Claude) 연동(모킹): `python3 scratch/hookflow-channel/test_anthropic.py`
- IP당 일일 횟수 제한: `python3 scratch/hookflow-channel/test_rate_limit.py` (5회 허용→6회 429·Claude 미호출, XFF 첫 IP·remote_addr, 캐시 히트 무료, 키 없음 무제한, 400 무차감, `/healthz`·`/api/load`·`/api/waitlist` 개방, 24시간 창 만료, `DAILY_IP_LIMIT` 덮어쓰기·0 해제, 동시 요청 원자성)
- 영구 로그 웹훅·통계: `python3 scratch/hookflow-log-webhook/test_permanent_log.py` (로컬 목 웹훅 2.5초 지연에도 응답 즉시 반환, signup/click/analyze_url payload 검증, `mode` live/cache/fallback, 웹훅 실패 시 실패 카운트, `/api/stats` 카운터, 웹훅 URL 비노출)
- 확장 기능: `python3 scratch/hookflow-channel/test_extended.py` (8개 언어 × 9개 채널, custom prompt, `/api/contact`, 칩·i18n·모달 마크업 검증)
- 프론트엔드(과거 기록): `node --check scratch/hf-i18n/app.js`, `node scratch/hf-i18n/smoke.js`, `node scratch/hf-i18n/flow.js`, `node scratch/hf-i18n/live.js`
