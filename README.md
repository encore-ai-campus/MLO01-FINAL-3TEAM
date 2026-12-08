# V.I.P · 고객 상담 관리 통합 플랫폼

## 1. 프로젝트 소개

V.I.P(VoC Intelligence Platform)는 여러 경로를 통해 인입된 고객 문의를 한 곳에서 관리하고 답변하는 고객 상담 통합 플랫폼입니다.

| 항목 | 내용 |
| --- | --- |
| 팀명 | Ti Cats |
| 프로젝트 기간 | 26.11.13 ~ 27.01.07 |
| 프로젝트 주제 | VoC 분석 모델의 무중단 배포 및 실시간 모니터링 시스템 |
| 팀원 | 김민서, 신동엽, 안길찬, 이인건, 이형인 |

## 2. 팀원 소개

| <img src="docs/team/shin-dongyeop.png" width="156" height="156" alt="신동엽"> | <img src="docs/team/lee-hyeongin.png" width="156" height="156" alt="이형인"> | <img src="docs/team/ahn-gilchan.png" width="156" height="156" alt="안길찬"> | <img src="docs/team/kim-minseo.png" width="156" height="156" alt="김민서"> | <img src="docs/team/lee-ingeon.png" width="156" height="156" alt="이인건"> |
| :---: | :---: | :---: | :---: | :---: |
| **신동엽(팀장)** | **이형인** | **안길찬** | **김민서** | **이인건** |
| 데이터 파이프라인<br>아키텍처 | PM / 서브기획<br>백엔드 | MLflow | 기획, 프론트엔드 | 인프라<br>데이터 파이프라인 |

## 3. 목차

- [1. 프로젝트 소개](#1-프로젝트-소개)
- [2. 팀원 소개](#2-팀원-소개)
- [4. 프로젝트 배경과 목표](#4-프로젝트-배경과-목표)
- [5. 주요 기능](#5-주요-기능)
- [6. 시스템 아키텍처](#6-시스템-아키텍처)
- [7. 기술 스택](#7-기술-스택)
- [8. MLOps 구현과 검증](#8-mlops-구현과-검증)
- [9. 로컬 실행](#9-로컬-실행)
- [10. 저장소와 관련 문서](#10-저장소와-관련-문서)

## 4. 프로젝트 배경과 목표

고객 문의가 여러 경로에서 접수될 경우, 상담원은 모든 경로를 번갈아가며 문의를 확인해야 합니다.

- **상담 이력 유지** — 문의 원문과 이전 답변, 처리 상태를 티켓에 함께 기록해 담당자가 바뀌어도 어디까지 안내했고 무엇을 더 확인해야 하는지 파악할 수 있도록 합니다.
- 모델 검증 : 서비스 운영이 중단되지 않은 채 새 감성 분류 모델을 검증합니다. 새로운 모델에 일부의 요청을 보낸 뒤 기존 모델과 오류율·응답시간을 비교합니다. 관측 결과에 따라 적용 범위를 넓히거나 기존 모델로 되돌릴 수 있도록 합니다.

## 5. 주요 기능

| 기능 | 상세 | 구현 범위·사용 조건 |
|---|---|---|
| 문의 통합 관리 | Gmail, Discord, 공식 홈페이지 등 여러 경로에서 접수된 문의를 한 곳에서 관리합니다. | 등록된 Discord 채널과 Gmail 사서함을 수집합니다. Gmail은 `VOC` 라벨을 사용하며, 홈페이지 문의는 CSV 샘플 적재를 지원합니다. |
| 문의 내용 요약 | 복잡한 문장이나 두개 이상의 내용이 섞여있는 문의를 핵심만 찾아 요약해 줍니다. | 상담 권한과 요약 모델 연결이 필요합니다. 처리 중인 티켓의 상세 화면에서 사용할 수 있습니다. |
| 감성 분류 및 언어 순화 | 고객의 감성 상태를 분류하고, 비속어가 포함된 문의를 순화된 언어로 보여줍니다. | 메시지별 감성 분석과 표현 순화는 해당 기능을 활성화한 Discord 수집 연결에 적용합니다. |
| 사내 문서 검색 | 키워드 또는 내용을 입력하면 관련성이 높은 문서를 찾아줍니다. | 관리자가 게시한 문서 중 상담사 소속 회사에서 현재 시행 중인 규정을 검색합니다. |

## 6. 시스템 아키텍처

<p align="left">
  <a href="docs/architecture/vip-readme-architecture.png"><img src="docs/architecture/vip-readme-architecture.png" width="75%" alt="V.I.P 전체 아키텍처. 고객 문의 접수부터 상담원 답변까지의 흐름과 규정 검색, 비동기 분석, 피처·학습, 모델 배포·관측을 보여줍니다."></a>
</p>

### 작업 영역별 세부 아키텍처

[문의 수집과 상담](#문의-수집과-상담) · [규정 문서 처리와 검색](#규정-문서-처리와-검색) · [피처 관리와 학습](#피처-관리와-학습) · [모델 선정과 배포](#모델-선정과-배포) · [데이터 리니지](#데이터-리니지) · [권한 관리](#권한-관리)

#### 문의 수집과 상담

<p align="left">
  <a href="docs/architecture/01-intake.png"><img src="docs/architecture/01-intake.png" width="75%" alt="문의 접수와 티켓 생성"></a>
  <br>Discord 메시지와 Gmail 문의가 들어오면 원본을 PostgreSQL Bronze에 보관하고 Kafka를 통해 Flink로 표준화 요청을 보냅니다. 표준화 결과는 PostgreSQL Silver에 저장되며, 티켓 생성 조건을 충족한 문의는 업무 티켓으로 등록됩니다.
</p>

<p align="left">
  <a href="docs/architecture/02-support.png"><img src="docs/architecture/02-support.png" width="75%" alt="티켓 분석과 상담원 답변"></a>
  <br>업무 티켓의 문의 본문을 분류·임베딩 작업에 전달합니다. 유형 결과는 담당자 배정에 쓰이고 순화본과 유사 티켓은 상담 화면에 표시되며, 상담원이 작성한 답변은 연결된 고객 채널로 전달됩니다.
</p>

#### 규정 문서 처리와 검색

<p align="left">
  <a href="docs/architecture/03-parser.png"><img src="docs/architecture/03-parser.png" width="75%" alt="규정 문서 파서"></a>
  <br>업로드한 규정 파일에서 문단·표·조항과 원문 위치를 추출합니다. 게시된 문서의 조항은 청킹·임베딩 단계로 전달됩니다.
</p>

<p align="left">
  <a href="docs/architecture/04-rag.png"><img src="docs/architecture/04-rag.png" width="75%" alt="사내 규정 검색과 근거 확인"></a>
  <br>상담원의 질문이 들어오면 소속 회사의 시행 중인 규정에서 관련 조항을 찾아 답변을 생성합니다. 검증한 답변과 인용 근거는 상담 화면으로 돌아갑니다.
</p>

#### 피처 관리와 학습

<p align="left">
  <a href="docs/architecture/07-feature-store.png"><img src="docs/architecture/07-feature-store.png" width="75%" alt="Feature Store의 온라인·과거 조회"></a>
  <br>티켓 접수 시점의 모델 입력과 피처 스냅샷을 PostgreSQL에 저장합니다. 피처를 사용하는 분류 작업에는 Feast·Redis의 온라인 조회 결과를 전달하고, 학습 데이터 구성에는 기준 시각의 과거 피처를 사용합니다.
</p>

<p align="left">
  <a href="docs/architecture/05-training.png"><img src="docs/architecture/05-training.png" width="75%" alt="상담 기록을 활용한 모델 학습"></a>
  <br>검수된 문의 라벨과 과거 피처로 구성한 데이터셋을 MinIO에 저장하고, Argo Workflows가 이를 학습·평가 작업에 전달합니다. 학습한 모델과 평가 결과는 배포 후보로 선택할 수 있도록 MLflow에 등록합니다.
</p>

#### 모델 선정과 배포

<p align="left">
  <a href="docs/architecture/08-model-selection.png"><img src="docs/architecture/08-model-selection.png" width="75%" alt="검색·분류·순화 모델 선정"></a>
  <br>검색·감성·유형 분류·순화 과제별 검증 데이터를 후보 모델에 입력합니다. 검색 품질, 분류 지표, 원뜻 보존 등 비교 결과는 시연 모델과 운영 후보를 선정하는 데 쓰입니다.
</p>

<p align="left">
  <a href="docs/architecture/06-canary.png"><img src="docs/architecture/06-canary.png" width="75%" alt="Stable·Canary 배포와 운영 검증"></a>
  <br>분류 워커의 감성 요청을 Traefik이 설정된 비율로 Stable 또는 Canary 모델에 전달합니다. Prometheus에서 수집한 요청·오류·응답시간 지표는 AnalysisRun의 승격·보류·복귀 판정에 쓰입니다.
</p>

#### 데이터 리니지

<p align="left">
  <a href="docs/architecture/09-lineage.png"><img src="docs/architecture/09-lineage.png" width="75%" alt="데이터와 답변 근거 역추적"></a>
  <br>티켓 번호, 모델 버전, 규정 답변 실행 ID를 출발점으로 각각 수집 원문, 학습·평가 데이터셋, 인용한 규정의 원문과 판본을 조회합니다.
</p>

#### 권한 관리

<p align="left">
  <a href="docs/architecture/10-rbac.png"><img src="docs/architecture/10-rbac.png" width="75%" alt="고객사 위임형 RBAC 설계안"></a>
  <br>이 설계안에서는 회사·팀·직원 정보와 공통 권한 목록을 회사별 직책에 연결합니다. 직원에 배정된 직책과 추가 권한은 이후 업무 요청의 권한 판정에 사용합니다.
</p>

## 7. 기술 스택

### 기본 서비스

| 영역 | 핵심 기술 | 사용처 |
|---|---|---|
| 상담 웹·API | Python 3.12, Django 5.2, Django Templates, JavaScript, Uvicorn | 티켓 목록·상세와 상담 화면을 렌더링하고, 문의 배정·이관·회신 API를 제공합니다. |
| 채널 연동 | Discord Gateway·REST API, Gmail API, Google OAuth 2.0 | Discord 문의와 Gmail의 `VOC` 라벨 메일을 수집하고, 연결된 채널의 원래 대화로 답변을 보냅니다. |
| 수집·정제 | SQLite, Apache Kafka 4.1.2, Apache Flink 2.1.3, Java 17 | 미발행 이벤트와 수집 위치를 SQLite에 기록합니다. Kafka가 이벤트를 전달하고, Flink가 채널별 메시지를 공통 형식으로 정제합니다. |
| 업무·벡터 저장 | PostgreSQL 16, pgvector | 수집 원본과 정제 결과, 티켓·상담 이력·분류 결과를 저장합니다. 유사 티켓과 규정 검색에 쓰는 임베딩 벡터도 보관합니다. |
| 로컬 실행 | Docker, Docker Compose | 상담 웹, 채널 수집기, PostgreSQL, Kafka, Flink를 컨테이너로 실행합니다. |

### 기능이나 배포 환경에 따라 연결하는 기술

| 영역 | 핵심 기술 | 사용처 |
|---|---|---|
| 상담 보조 AI | Ollama, Qwen2.5 1.5B, Runpod, Gemma | 티켓 요약·규정 답변·표현 순화에 로컬 Qwen을 사용합니다. Runpod를 연결한 환경에서는 Gemma를 호출할 수 있습니다. |
| 유사 티켓·규정 검색 | Qwen3-Embedding-0.6B, Sentence Transformers, Qdrant | 티켓과 규정 조항을 벡터로 변환합니다. Qdrant를 연결한 환경에서는 벡터 검색용 색인으로 사용합니다. |
| 사내 규정 문서 처리 | Docling, Tesseract OCR, pdfplumber, 문서 형식별 파서 | 업로드한 규정 문서에서 본문과 표를 추출합니다. 스캔 PDF는 한글·영문 OCR을 사용하며, PDF 레이아웃 분석에는 별도 워커를 연결합니다. |
| 분류 모델 학습·서빙 | PyTorch, Hugging Face Transformers, KLUE-BERT, FastAPI | 감성·카테고리 분류 모델을 학습하고 별도 추론 API로 제공합니다. |
| 피처·학습·모델 관리 | Feast, Redis, MinIO, Parquet, Argo Workflows, MLflow | 고객 피처를 관리하고 학습·평가 데이터셋을 저장합니다. 학습 작업을 실행하고 실험 결과와 모델 버전을 기록합니다. |
| 모델 배포·트래픽 전환 | Kubernetes, Helm, Argo CD, Argo Rollouts, Traefik | 추론 서버를 배포하고 감성 분류 요청을 Stable·Canary에 나눕니다. 관측 결과에 따라 후보를 승격하거나 기존 모델로 복귀합니다. |
| 모니터링·자동화 | Prometheus, Grafana, GitHub Actions | 수집·정제 상태와 모델별 요청량·오류율·응답시간을 확인합니다. GitHub Actions에서 코드와 배포 설정을 검증합니다. |

## 8. MLOps 구현과 검증

### 구현 범위

| 단계 | 구현 내용 |
|---|---|
| **데이터 준비와 학습** | 검수한 문의 라벨로 학습 데이터셋을 만들고, 별도로 고정한 평가셋에서 감성·카테고리 분류 성능을 측정합니다. 데이터셋은 버전별로 MinIO에 저장하고, Argo Workflows로 학습과 평가를 실행합니다. |
| **모델 등록과 추적** | MLflow에 학습 실행과 모델 버전을 등록합니다. 등록 모델에서 사용한 데이터셋과 평가 결과를 추적할 수 있습니다. |
| **카나리 배포** | MLflow에 등록된 후보를 선택하고, Argo Rollouts와 Traefik으로 새 감성 분류 요청의 일부를 후보 모델(Canary)에 보냅니다. 나머지 감성 요청과 카테고리 분류 요청은 기존 모델(Stable)이 처리합니다. |
| **승격·보류·복귀** | 버전별 요청 수, HTTP 오류율, HTTP·모델 응답시간 p95를 관측합니다. 기준을 충족하면 다음 배포 단계로 진행하고, 표본이 부족하면 판정을 보류합니다. 복귀 조건에 해당하면 새 감성 분류 요청을 Stable로 돌립니다. |

[학습·모델 등록 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/ml/training/README.md) · [카나리 배포·복귀 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/infra/local-release/README.md#감성-canary-적용-순서)

### 실제 검증 결과

| 검증 대상 | 평가 조건과 결과 |
|---|---|
| **감성 분류 모델 선정** | 동일한 검증 문장 **40,002건**에서 KLUE-BERT v1·v3와 A.X-Encoder를 비교했습니다. 부정으로 분류된 문의를 순화 단계에 보내는 흐름에 맞춰 **부정 재현율**을 우선했고, 실제 부정 12,090건 중 11,192건을 찾아 **92.57%**를 기록한 **KLUE-BERT v1**을 선정했습니다. A.X와 비교해 부정 문의를 **241건 더 찾았고**, 중립·긍정을 부정으로 분류한 건수도 **267건 더 많았습니다**. [감성 모델 선정 보고서](docs/references/vip-sentiment-model-selection.pdf) |
| **표현 순화 모델 선정** | KOTOX 원문 230개에 네 가지 표기 조건을 적용해 모델당 **920건**을 비교했습니다. 최종 선정에는 평문·쉬움·보통 **690건**의 가중 점수를 사용했고, **Gemma 4 E4B IT LoRA 2에포크**가 **67.77점**으로 선정됐습니다. 가중 중대 오류율은 **9.52%**로 기본 모델의 **7.84%**보다 높았습니다. 이 결과는 사람의 최종 검수 전 자동 채점 결과입니다. [표현 순화 모델 선정 보고서](docs/references/vip-gemma-softening-model-selection.pdf) |
| **저장소 자동 검증** | `develop`의 `fd77606` 커밋에서 학습 데이터 격리·진행 상태, 분류 워커, 추론 API, MLflow 모델 로딩, Helm 배포 설정 검증이 통과했습니다. [GitHub Actions 실행 기록](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/actions/runs/47779751435) |

### 후속 검증 항목

- **실제 상담에서의 분류·순화 품질** — 1:1 문의를 모델 예측과 무관하게 표집해 감성 정답과 순화 필요 여부를 각각 표시합니다. 부정 문의 누락, 불필요한 순화 호출, 순화 전후의 공격 표현 노출, 원뜻과 사실의 보존 여부를 확인합니다.
- **실채널 카나리 승격·복귀** — 배포한 모델 버전, 관측 시간, 실제 트래픽 비율, 버전별 오류율·응답시간과 판정 결과를 기록합니다. 복귀 시에는 새 요청이 Stable로 돌아가는지 확인합니다. 합성 티켓과 고정 응답 모델을 사용하는 격리 시연 절차는 저장소에 정의돼 있습니다. [로컬 카나리 시연 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/infra/canary-demo/README.md)

## 9. 로컬 실행

### 1. 사전 준비

Git, Python 3.12, Docker Engine과 Docker Compose를 준비합니다. 초기 설정에 사용할 **테스트용 Discord 텍스트 채널 ID와 봇 토큰**도 준비합니다.

```bash
git clone --branch develop https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM.git
cd MLO01-FINAL-3TEAM
python3 src/collector/prepare.py
```

초기화 스크립트는 Discord 채널 ID를 `.env`에 기록하고, 봇 토큰·DB 비밀번호·Django 서명 키를 `.local/collector/`에 저장합니다.

### 2. Docker Compose로 실행

```bash
docker compose up -d --build ticket-desk db-worker
docker compose ps -a
```

`init-db-topics`가 종료 코드 `0`으로 끝나고 `ticket-desk`가 `healthy` 상태인지 확인합니다.

### 3. 로그인과 티켓 화면 확인

1. [로그인 화면](http://127.0.0.1:18082/login/)에서 준비된 로컬 상담사 계정으로 로그인합니다.
2. [전체 티켓](http://127.0.0.1:18082/tickets/)과 [내게 할당된 티켓](http://127.0.0.1:18082/tickets/?scope=mine) 화면을 확인합니다. 접수하거나 배정한 문의가 없으면 빈 목록이 표시됩니다.

빈 DB에서는 로그인 화면까지 확인할 수 있습니다. 티켓 화면을 확인하려면 직원 계정과 `ticket.read` 권한이 있는 테스트 DB가 필요합니다.

실제 문의를 수집하거나 회신하려면 채널을 추가로 연결합니다. [Discord·Gmail 수집 설정](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/collector/README.md) · [Gmail 회신 설정](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/docs/gmail-ticket-replies.md)

## 10. 저장소와 관련 문서

### 핵심 디렉터리

서비스 구현은 저장소의 `develop` 브랜치에 있습니다. 아래 구조는 `fd77606` 커밋을 기준으로 정리했습니다. [저장소 코드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/tree/fd77606)

| 경로 | 역할 |
|---|---|
| `src/backend/` | Django 상담 웹과 API. 계정·권한, 티켓·배정·협업, 사내 규정 검색과 모델 운영 화면 |
| `src/collector/` | Discord·Gmail 수집기, Kafka 이벤트 발행, Flink 메시지 표준화, PostgreSQL 스키마 |
| `src/contracts/` | 수집 이벤트, 분류 API, 학습 데이터셋, 임베딩의 입출력 규격 |
| `src/workers/` | 대기 중인 티켓을 분류하고, 티켓과 규정 문서의 임베딩을 생성하는 워커 |
| `src/ml/` | 분류 모델의 학습·평가·등록과 추론 서버, 상담 요약 모델 설정 |
| `src/infra/` · `src/monitoring/` | Helm·Argo 배포, 격리 카나리 시연, Prometheus·Grafana 지표와 대시보드 |
| `docs/` · `tools/` · `.github/workflows/` | 화면 설계·연동 문서, 시연·측정 도구, GitHub Actions 검증 워크플로 |

### 기획·요구사항·발표 자료

| 문서 | 링크 상태 |
|---|---|
| 기획서 | 공유 위치 확정 후 링크 추가 |
| 요구사항 정의서 | 공유 위치 확정 후 링크 추가 |
| WBS | 미확인 |
| 발표 자료 | 공유 위치 확정 후 링크 추가 |

### 실행·운영 가이드

| 문서 | 내용 |
|---|---|
| [Discord·Gmail 수집기 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/collector/README.md) · [Gmail 회신 설정](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/docs/gmail-ticket-replies.md) | 채널 연결, 수집 권한, 티켓 생성과 회신 설정 |
| [모델 학습과 리니지](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/ml/training/README.md) · [모델 추론 서버](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/ml/serving/README.md) | 학습·평가 데이터셋, 모델 등록, 추론 서버 실행 |
| [격리 카나리 시연](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/infra/canary-demo/README.md) · [팀 시연 서버 배포](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/infra/local-release/README.md) | 합성 티켓으로 트래픽 전환 검증, 실제 모델 배포와 복귀 절차 |
| [모니터링 가이드](https://github.com/encore-ai-campus/MLO01-FINAL-3TEAM/blob/fd77606/src/monitoring/README.md) | Prometheus·Grafana 실행과 파이프라인·추론·카나리 지표 확인 |
