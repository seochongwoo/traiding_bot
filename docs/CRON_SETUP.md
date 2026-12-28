# 외부 무료 크론 (`cron-job.org`) 연동 가이드

GitHub Actions의 기본 `schedule` 크론은 무료 러너 큐 지연 및 스로틀링 때문에 **매시간 정시 실행이 보장되지 않으며(실제 하루 4~6회 수준)**, 한국 정규장 핵심 시간대(`09:00~11:30 KST`)를 통째로 놓치는 문제가 발생했습니다.

반면 `workflow_dispatch` API 호출은 **거의 즉시(1분 이내)** 실행되므로, 무료 외부 스케줄러 **`cron-job.org`**로 GitHub Actions를 호출하면 서버 비용 `0원`으로 정시 실행을 확보할 수 있습니다.

---

## 1. GitHub Fine-grained Personal Access Token 발급

1. GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens**
2. **Generate new token** 클릭
   - **Token name**: `traiding-bot-cron`
   - **Expiration**: 원하는 기간 선택 (예: 90일 또는 1년)
   - **Repository access**: `Only select repositories` → `seochongwoo/traiding_bot` 선택
   - **Permissions → Repository permissions → Actions**: **`Read and write`** (나머지 모두 No access)
3. 생성된 토큰(`github_pat_...`) 복사

---

## 2. `cron-job.org` Cronjob 설정

1. https://cron-job.org 무료 가입 및 로그인 → **CREATE CRONJOB**
2. **General**
   - **Title**: `traiding_bot workflow_dispatch`
   - **URL**:
     ```text
     https://api.github.com/repos/seochongwoo/traiding_bot/actions/workflows/trading_bot.yml/dispatches
     ```
3. **Advanced**
   - **Request method**: `POST`
   - **Headers**:
     - `Authorization`: `Bearer <발급받은_토큰>`
     - `Accept`: `application/vnd.github+json`
     - `X-GitHub-Api-Version`: `2022-11-28`
     - `Content-Type`: `application/json`
   - **Request body**:
     ```json
     {"ref":"main"}
     ```
4. **Execution schedule** (시간대: `Asia/Seoul (KST)`)
   - **정규장 (월~금)**: `09:05`, `09:30`, `10:00`, `10:30`, `11:00`, `12:00`, `13:00`, `14:00`, `15:00`, `15:35`
   - **장외 뉴스 스캔 (선택)**: `20:00`, `07:30`
   - 하루 12회 × 평균 1.5분 × 22거래일 ≈ **약 396분 / 월** (GitHub Actions 무료 한도 월 2,000분 내 여유)

---

## 3. 동작 확인

- `cron-job.org`에서 **TEST RUN** 클릭 → HTTP **`204 No Content`** 응답이 오면 정상!
- GitHub 레포의 **Actions** 탭에서 `Serverless AI Trading Bot`이 `workflow_dispatch` 이벤트로 즉시 실행되는지 확인하세요.
- 안정적으로 동작하는 것을 확인한 뒤에는 `.github/workflows/trading_bot.yml`의 기존 `schedule:` 블록을 제거하거나 백업용 1일 1회로 줄여 중복 실행을 방지할 수 있습니다.
