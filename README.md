<p align="center">
  <img src="docs/readme-assets/vip-logo.png" width="460" alt="V.I.P · VoC Intelligence Platform">
</p>

<h1 align="center">V.I.P · 고객 상담 통합 플랫폼</h1>

<p align="center"><strong>Discord/Gmail 등 여러 채널에서 흩어진 고객 문의를 한곳에서 접수하고 답변합니다.</strong></p>

<p align="center"><strong>데이터 엔지니어링</strong> · Kafka·Flink 수집·정제 · 중복·실패 처리 · 데이터 리니지 · 학습 데이터 버전 관리<br>

## 1. 프로젝트 개요

### 프로젝트 배경 및 목적

VoC 상담사는 흩어진 문의 이력을 확인하고 고객의 불만에 답변하는 과정에서 폭언에 노출됩니다. V.I.P는 문의와 답변 이력을 티켓으로 모아 상담사의 업무 부담을 줄입니다.

| 핵심 목적 | V.I.P에서 지원하는 방식 |
| --- | --- |
| **원문 순화** | 원문을 보존하면서 고객의 요청은 유지하고 공격적인 표현은 순화해 보여줍니다. |
| **고객사 주도 Canary배포** | 권한을 가진 고객사 엔지니어가 검수 라벨을 활용해 분류 모델을 다시 학습하고 평가합니다. |
| **데이터 리니지** | 티켓의 분석 결과에서 정제 데이터와 수집 원문까지 되짚어 이상이 발생한 단계를 확인합니다. |

## 2. 팀 소개

<table align="center">
  <tbody>
    <tr>
      <td align="center" width="156"><img src="docs/readme-assets/shin-dongyeop.png" width="146" alt="신동엽 · 팀장"></td>
      <td align="center" width="156"><img src="docs/readme-assets/lee-hyeongin.png" width="146" alt="이형인"></td>
      <td align="center" width="156"><img src="docs/readme-assets/ahn-gilchan.png" width="146" alt="안길찬"></td>
      <td align="center" width="156"><img src="docs/readme-assets/kim-minseo.png" width="146" alt="김민서"></td>
      <td align="center" width="156"><img src="docs/readme-assets/lee-ingeon.png" width="146" alt="이인건"></td>
    </tr>
    <tr>
      <td align="center" valign="top"><strong>신동엽 · 팀장</strong><br><sub>데이터 파이프라인 · 아키텍처</sub></td>
      <td align="center" valign="top"><strong>이형인</strong><br><sub>PM · 서브기획 · 백엔드</sub></td>
      <td align="center" valign="top"><strong>안길찬</strong><br><sub>MLflow</sub></td>
      <td align="center" valign="top"><strong>김민서</strong><br><sub>기획 · 프론트엔드</sub></td>
      <td align="center" valign="top"><strong>이인건</strong><br><sub>데이터 파이프라인 · 인프라</sub></td>
    </tr>
    <tr>
      <td align="center"><a href="https://github.com/sdyeob"><img src="docs/readme-assets/team-github/sdyeob.png" width="124" alt="GitHub @sdyeob"></a></td>
      <td align="center"><a href="https://github.com/LEEHYUNGIN"><img src="docs/readme-assets/team-github/leehyungin.png" width="124" alt="GitHub @LEEHYUNGIN"></a></td>
      <td align="center"><a href="https://github.com/Lear-an"><img src="docs/readme-assets/team-github/lear-an.png" width="124" alt="GitHub @Lear-an"></a></td>
      <td align="center"><a href="https://github.com/choy1372-sudo"><img src="docs/readme-assets/team-github/choy1372-sudo.png" width="124" alt="GitHub @choy1372-sudo"></a></td>
      <td align="center"><a href="https://github.com/2eelogan"><img src="docs/readme-assets/team-github/2eelogan.png" width="124" alt="GitHub @2eelogan"></a></td>
    </tr>
  </tbody>
</table>

## 3. 상담 기능

| 기능 | 상담원이 할 수 있는 일 |
| --- | --- |
| **접수·배정·답변** | 원문과 상담 이력을 확인하고 담당자를 배정하거나 이관. 작성한 답변은 연결된 고객 채널로 회신 |
| **유형·감성 분류** | 분석 결과를 확인하고 문의 유형을 담당 부서 배정에 활용 |
| **요약·표현 순화** | 모델이 연결된 환경에서 티켓을 요약. 순화가 활성화된 Discord 연결에서 부정 메시지의 순화 결과 확인 |
| **유사 티켓 검색** | 현재 문의와 관련된 기존 티켓을 찾아 처리 사례 참고 |
| **사내 규정 검색** | 소속 회사에서 시행 중인 규정의 관련 조항과 답변 근거 확인 |

## 4. 화면 설계와 역할별 권한

| 구분 | 역할 | 화면·권한 범위 |
| --- | --- | --- |
| **서비스 제공팀** | 운영자 | Grafana 일부 조회, 서버 배포·관제·오류 대응, 고객사 슈퍼 어드민 계정 생성 |
| **고객사** | 슈퍼 어드민 | 엔지니어 관리자·일반 엔지니어·VoC 관리자·스태프 계정 생성·삭제 및 권한 관리 |
| **고객사** | 엔지니어 관리자 | 일반 엔지니어 권한 + 엔지니어 계정 생성·수정·삭제 |
| **고객사** | 일반 엔지니어 | Grafana 전체 조회, 데이터 리니지, 모델 학습 |
| **고객사** | VoC 관리자<br>(스태프 관리자) | 마이페이지, 업무 대시보드, 티켓 목록, 팔로업, 수신함, 전체 설정, 스태프 계정 생성 |
| **고객사** | 스태프 | 마이페이지, 티켓 목록, 팔로업, 수신함, 개인 설정 |

**DB 접근 정책** — DB `engineer` 계정에는 `public.ticket` 접근 권한을 부여하지 않습니다.

## 5. 데이터 파이프라인

**원문을 보존하고 채널별 메시지를 공통 스키마로 변환해 상담 티켓에 연결합니다.**

<p align="center">
  <a href="docs/readme-assets/vip-integrated-architecture.png"><img src="docs/readme-assets/vip-integrated-architecture.png" width="1100" alt="V.I.P 통합 데이터 아키텍처. 문의 수집·정제에서 상담 티켓, 검수 데이터 학습, 카나리 배포와 지표 관측까지 이어지는 흐름을 보여줍니다."></a>
</p>

### 이벤트 흐름 상세

| 단계 | 구현 방식 |
| --- | --- |
| **원본 수집** | SQLite에 발행 대기열과 수집 위치를 기록하고, Kafka의 수신 확인 후 발행 상태를 갱신합니다. |
| **Bronze 기록** | PostgreSQL에 원본 JSON과 표준화 Outbox를 같은 트랜잭션으로 저장합니다. |
| **Flink 표준화** | <code>voc.standardize.request.v4</code>를 읽고 공통 19개 필드로 변환해 <code>voc.standardized.v4</code>에 발행합니다. |
| **Silver 적재** | 정제 결과를 저장하고, `event_id`로 Bronze 원문과 연결합니다. |
| **티켓·분석 작업** | 업무 채널에 연결된 고객 문의의 티켓·첫 메시지·분석 요청을 함께 저장합니다. |
| **학습 데이터** | Gold 검수 라벨과 Feast 과거 피처로 학습·고정 평가 데이터를 구성합니다. 피처가 설정된 분류 워커는 Feast·Redis를 통해 온라인 피처를 조회합니다. |

### 데이터 품질과 장애 복구

| 상황 | 처리 방식 | 확인 방법 |
| --- | --- | --- |
| **이벤트 중복 전달** | 같은 `event_id`로 재전송하며, DB의 유일 키로 중복 적재를 막습니다. | 적재된 이벤트를 조회해 Bronze와 Silver의 스키마 버전별 레코드가 각각 1건인지 확인합니다. |
| **정제 실패** | 본문·시각·MIME 오류를 검토 토픽(`voc.standardize.review.v4`)으로 분기합니다. | `voc.review_event`의 실패 사유와 Bronze 원문을 비교해 재처리 대상을 확인합니다. |

### 데이터 리니지

| 출발점 | 확인 경로 |
| --- | --- |
| **티켓 번호** | 연결된 `source_event_id` → Silver 표준 필드 → Bronze 수집 원문 |
| **등록 모델 버전** | MLflow 학습 실행 → 학습·평가 데이터셋과 지표 → MinIO 산출물 |
| **학습 데이터 재현성** | 학습 기준 시각·Feast 피처 조회 조건 → MinIO 데이터셋 버전·파일 해시로 당시 학습·평가 입력 확인 |
| **규정 답변 기록** | 검색에서 인용한 조항 → 규정 문서와 판본 |

## 6. 데이터베이스 설계

원본 문의가 정제 데이터와 상담 티켓으로 연결되고, 티켓에서 만든 피처가 학습 데이터셋과 학습 실행에 사용됩니다. 아래는 이 흐름에 해당하는 주요 테이블 관계입니다.

[![핵심 테이블 8개의 컬럼과 관계를 보여주는 ERD](docs/readme-assets/vip-core-erd.png)](docs/readme-assets/vip-core-erd.png)

[전체 PostgreSQL ERD 그림 보기](docs/erd/postgresql-erd.svg) · [편집용 ERD 원본 (.erd)](docs/erd/erd.erd)

## 7. 모델 운영과 검증

### 구현 범위

| 단계 | 구현 내용 |
| --- | --- |
| **학습·평가** | Argo Workflows로 학습을 실행하고 고정 평가셋에서 감성·카테고리 분류 성능을 측정합니다. |
| **모델 등록** | MLflow에 학습 실행, 모델 버전, 데이터셋과 평가 결과를 기록합니다. |
| **카나리 배포** | Argo Rollouts·Traefik으로 감성 요청 일부를 Canary에 보냅니다. 카테고리 요청은 별도 Stable 경로에서 처리합니다. |
| **승격·보류·복귀** | 버전별 요청 수, HTTP 오류율, HTTP·모델 응답시간 p95로 적용 확대·보류·복귀를 판단합니다. |

### 실제 검증 결과

| 검증 대상 | 평가 조건 | 결과 |
| --- | --- | --- |
| **감성 분류** | 검증 문장 **40,002건**에서 부정 재현율 비교 | **KLUE-BERT v1 · 92.57%**. A.X-Encoder 대비 부정 문의 **241건 추가 탐지**, 중립·긍정의 부정 오분류 **267건 증가**. |
| **표현 순화** | 모델당 **920건** 자동 평가, **690건** 가중 비교로 선정 | **Gemma 4 E4B IT LoRA 2에포크 · 67.77점**. 가중 중대 오류율 **9.52%** (기본 모델 **7.84%**). |
| **유사 티켓 검색** | **300건**에서 상위 5개 추천을 의미 기준으로 자동 평가 | **Qwen 원본 · Hit@5 80.0% (240/300)**. 5건 추천 화면의 우선 후보. |
| **저장소 자동 검증** | <code>develop</code> 커밋 <code>fd77606</code> | 학습 데이터 격리·진행 상태, 분류 워커, 추론 API, MLflow 모델 로딩, Helm 설정 검증 통과. |

**후속 검증** — 실제 상담 표본의 사람 검수와 실채널 카나리 승격·복귀.

## 8. 기술 스택

| 영역 | 핵심 기술 |
| --- | --- |
| **데이터 수집·처리** | ![SQLite](docs/readme-assets/stack/sqlite.svg) ![Apache Kafka](docs/readme-assets/stack/apache-kafka.svg) ![Apache Flink](docs/readme-assets/stack/apache-flink.svg) ![PostgreSQL](docs/readme-assets/stack/postgresql.svg) |
| **상담 웹·검색** | ![Django](docs/readme-assets/stack/django.svg) ![JavaScript](docs/readme-assets/stack/javascript.svg) ![pgvector](docs/readme-assets/stack/pgvector.svg) ![Qwen3-Embedding](docs/readme-assets/stack/qwen3-embedding.svg) |
| **피처·학습·서빙** | ![Feast](docs/readme-assets/stack/feast.svg) ![Redis](docs/readme-assets/stack/redis.svg) ![MinIO](docs/readme-assets/stack/minio.svg) ![Argo Workflows](docs/readme-assets/stack/argo-workflows.svg) ![MLflow](docs/readme-assets/stack/mlflow.svg)<br>![PyTorch](docs/readme-assets/stack/pytorch.svg) ![FastAPI](docs/readme-assets/stack/fastapi.svg) |
| **배포·관측** | ![Docker Compose](docs/readme-assets/stack/docker-compose.svg) ![Kubernetes](docs/readme-assets/stack/kubernetes.svg) ![Helm](docs/readme-assets/stack/helm.svg) ![Argo CD](docs/readme-assets/stack/argo-cd.svg) ![Argo Rollouts](docs/readme-assets/stack/argo-rollouts.svg)<br>![Traefik](docs/readme-assets/stack/traefik.svg) ![Prometheus](docs/readme-assets/stack/prometheus.svg) ![Grafana](docs/readme-assets/stack/grafana.svg) ![GitHub Actions](docs/readme-assets/stack/github-actions.svg) |

### 기술별 사용처

| 영역 | 역할 |
| --- | --- |
| **데이터 수집·처리** | 채널 수집, 이벤트 전달, 메시지 표준화, 원본·정제 데이터 저장 |
| **상담 웹·검색** | 상담 화면 제공, 문의·규정 벡터화, 유사 사례와 근거 검색 |
| **피처·학습·서빙** | 시점별 피처 조회, 데이터셋 보관, 학습 실행과 추론 제공 |
| **배포·관측** | 환경별 배포, 감성 요청 가중치 조정, 운영 지표 관측과 자동 검증 |

## 9. 실행과 운영 문서

Git, Python 3.12, Docker Compose와 테스트용 Discord 채널 ID·봇 토큰을 준비합니다.

```bash
git clone --branch develop https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM.git
cd MLO01-FINAL-3TEAM
python3 src/collector/prepare.py
docker compose up -d --build ticket-desk db-worker
docker compose ps -a
```

`init-db-topics`의 종료 코드가 `0`이고 `ticket-desk`가 `healthy`인지 확인합니다. 티켓 조회에는 직원 계정과 `ticket.read` 권한이 있는 테스트 DB가 필요합니다. [로컬 로그인](http://127.0.0.1:18082/login/) · [초기 계정 설정](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/README.md#티켓-목록-실행)

### 운영 문서

| 문서 | 내용 |
| --- | --- |
| [수집기 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/collector/README.md) · [Gmail 회신](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/docs/gmail-ticket-replies.md) | 채널 연결, 표준화, 티켓 생성과 회신 |
| [학습과 리니지](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/ml/training/README.md) · [추론 서버](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/ml/serving/README.md) | 피처와 데이터셋, 모델 등록·로딩 |
| [카나리 적용·복귀](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/infra/local-release/README.md#감성-canary-적용-순서) · [모니터링](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/monitoring/README.md) | 트래픽 배분, 판정 조건과 지표 |
| [격리 카나리 시연 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/infra/canary-demo/README.md) | 테스트 환경에서 트래픽 전환과 복귀 확인 |

## 10. 프로젝트 한 줄 회고

| 팀원 | 한 줄 회고 |
| --- | --- |
| 신동엽 | 기재예정 |
| 이형인 | 기재예정 |
| 안길찬 | 기재예정 |
| 김민서 | 기재예정 |
| 이인건 | 기재예정 |
