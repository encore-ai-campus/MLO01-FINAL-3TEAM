# VoC 모니터링

Grafana는 7개 운영 메인 대시보드와 1개 단계 상세 화면을 제공한다. 실제 Canary Rollout과 독립 모델 서비스 지표를 구분한다.

### 회사별 모델 운영 기록

관리자 웹에 `VOC_GRAFANA_URL`을 지정하면 모델 교체 검토 화면에서 해당 회사와 업무가 선택된 [모델 운영 기록](http://127.0.0.1:13000/d/voc-model-guard/model-guard)을 열 수 있다. Grafana 로그인이 필요하다. 이 대시보드는 운영자가 쓰며, 회사 필터는 표시 범위를 선택한다. DB 워커의 후보 정책, 복귀 시각 및 수집 ID별 분류 이력을 제공한다. 호출 성능은 분류·Canary 화면에서 확인한다. 비용은 모델 엔드포인트가 응답 헤더 `X-Inference-Cost-KRW`로 해당 호출의 청구 금액을 제공한 경우에 기록한다. 금액이 누락된 구간은 미수집으로 표시한다.

로컬에서 실제 체크포인트로 분류하려면 기존 Compose에 `src/workers/classification/compose.classification.yaml`을 추가한다. `VOC_CLASSIFICATION_COMPANY`에는 수집 경로가 연결된 회사 UUID, `VOC_STABLE_MODEL_DIR`과 `VOC_CANARY_MODEL_DIR`에는 체크포인트 디렉터리, `VOC_DOMAIN_MAP_FILE`에는 업무 도메인 UUID와 라벨을 연결한 JSON 파일을 지정한다. 두 버전 이름은 `STABLE_MODEL_VERSION`과 `CANARY_MODEL_VERSION`에 지정한다. 아래 명령은 저장소 루트에서 실행한다.

```sh
docker compose -f compose.yaml -f src/monitoring/compose.monitoring.yaml -f src/workers/classification/compose.classification.yaml up -d --build db-worker jobmanager taskmanager classification-worker canary-model grafana
```

감성과 세부유형의 후보 배정 비율은 각각 `SENTIMENT_CANARY_PERCENT`와 `CATEGORY_CANARY_PERCENT`로 정한다. 세부유형을 켤 때는 후보 모델이 해당 분류를 지원하도록 `CANARY_ANALYSIS_KINDS=sentiment,category`와 도메인 매핑을 함께 지정한다. 두 배정률의 기본값은 0이다.

워커는 회사·업무·후보 버전마다 최근 30분에 서로 다른 문의 3건이 연속 실패하면 후보 배정을 0%로 고정한다. 성공한 후보 호출은 이전 실패 연속 기록을 끊고, 같은 문의의 재시도는 한 건으로 센다. 실제 서빙 버전을 회사 기준과 연결하면 최소 호출량 이후의 후보 오류율·p95 상한도 적용한다. 복귀 후 새 호출과 대기 중인 재시도는 기존 모델을 사용한다. 이미 전송된 호출은 실제 시도 이력에 남는다. 같은 후보를 재시작해도 차단은 유지하며, 새 후보를 배포할 때는 고유한 릴리스 버전을 지정한다. 합성 재생은 기본적으로 운영 판정에서 제외한다. 다른 회사의 업무와 분리한 로컬 검증 워커에서만 `VOC_GUARD_REPLAYS=1`로 재생 장애 시험을 할 수 있다.

## 기존 수집 프로젝트에서 실행

기존 Compose 프로젝트가 PostgreSQL 초기화를 마친 상태에서 저장소 루트에서 실행한다. 수집기가 별도 프로젝트 이름을 쓰면 모니터링 명령에도 같은 이름을 지정한다.

~~~bash
(
  umask 077
  mkdir -p .local/monitoring
  chmod 700 .local/monitoring
  for key in reader-password grafana-password; do
    test -s ".local/monitoring/$key" || openssl rand -hex 32 > ".local/monitoring/$key"
    chmod 644 ".local/monitoring/$key"
  done
)
docker compose -f compose.yaml -f src/monitoring/compose.monitoring.yaml up -d --build grafana
~~~

- Grafana [파이프라인](http://127.0.0.1:13000/d/voc-pipeline/pipeline) · [통합 현황](http://127.0.0.1:13000/d/voc-overview) · [카나리 배포](http://127.0.0.1:13000/d/voc-deployment/deployment)
- Prometheus [수집 대상](http://127.0.0.1:19090/targets)

Grafana 초기 로그인 이름은 `admin`이다. 초기 비밀번호는 `.local/monitoring/grafana-password`에 있다. 정해진 포트가 이미 사용 중이면 `VOC_GRAFANA_PORT`, `VOC_PROMETHEUS_PORT`를 지정한다.

`monitor-db`는 모니터링 전용 스키마 `voc_monitor`와 조회 계정 `voc_monitor_reader`를 구성한다. Grafana의 DB 계정은 모니터링 뷰만 읽는다. 지표 수집기는 PostgreSQL 큐 조회, Flink REST 조회와 수집 상태 볼륨의 읽기 전용 마운트를 사용한다.

독립 테스트 Compose 프로젝트를 시작할 때도 원본 Compose의 `DISCORD_CHANNEL_ID` 보간이 필요하다. 모니터링 서비스만 시작하는 테스트 프로젝트에서는 `DISCORD_CHANNEL_ID=0`을 지정한다. 포트와 비밀번호 파일 경로는 다른 프로젝트와 구분한다.

## 운영 대시보드 구조 (v2)

| 화면 | 확인하는 핵심 지표 |
| --- | --- |
| [통합 운영 현황](/d/voc-overview) | 수집기/정제/추론 준비, 정제 큐 적체, 배포 일치, Docker 및 Argo 상태, 학습·스토리지 Deployment |
| [데이터 파이프라인](/d/voc-pipeline) | 채널 상태, 발행/실행/인덱스 적체, 지연, 누락·중복·검토, Flink 체크포인트 |
| [분류·Canary](/d/voc-deployment) | Mac Traefik 설정/실측 비율, 모델 준비·표본·P95·오류율, CPU/RAM 한도 대비, 실제 운영 분류 기록 |
| [임베딩·검색](/d/voc-embedding) | 활성 백엔드·Standby, 요청 유형별 P95·성공률·큐, Failover/Failback, 인덱스 대기 |
| [학습 및 품질](/d/voc-model-guard) | 학습 실행/등록, 실제 평가셋별 F1·행 수, 기존 DB 워커 정책 |
| [CI/CD](/d/voc-cicd) | develop CI, AMD64·ARM64 빌드 시간, GHCR 게시, 운영 커밋 일치, 웹 응답 및 실패율 |
| [Agent 판단 추적](/d/voc-agent-decisions) | 도구 선택·재시도, 인자명, 결정, 최종 결과, 이관 사유와 소요 시간 |
| [단계 상세](/d/voc-pipeline-stage) | 원본 ID, 수집/저장/검토 시각, 정제 작업 기록 |

### Agent 판단 추적

V0009 적용 후 Worker와 Grafana를 갱신한다. 기존 PostgreSQL 데이터 소스 `voc-postgres`가
`voc_monitor.agent_decisions` 뷰를 1분마다 조회한다. 전체 회사의 실행을 시작 시각 기준으로 집계한다.
호출별 뷰 `voc_monitor.agent_decisions_calls`는 intent 호출만 제공한다. 통합 표는 실행마다 한 번 집계한다.
판단 상세 표는 최근 200회 내에서 티켓별로 시간순 번호를 부여한다. 호출에 실패하면 결정 칸에 해당 오류를 표시한다.
티켓 끝 6자리를 누르면 전체 UUID로 상세 표를 필터링한다. 상단 입력란에 ALL을 입력하면 필터가 해제된다.
호출 시간은 호출 시작부터 응답 처리까지의 경과 시간이다.
모델이 고른 사유 코드를 정해진 한국어 문구로 표시한다. ASK는 부족한 정보, SEARCH는 정책 분야,
HANDOFF는 요청 유형을 함께 표시한다. 모델 내부 사고 과정이나 고객 원문은 근거 필드에 저장하지 않는다.
기존 Worker의 근거 없는 호출도 지원한다. 잘못된 근거는 해당 항목만 비우고 실행 인자는 별도로 검증한다.

한 실행에 여러 번 시도한 도구는 호출 순서대로 표시한다. 상세 표에서 실행 ID로 대조할 수 있다.
`SEARCH → SEARCH → HANDOFF`는 모델이 검색을 선택하고 Agent도 검색을 진행한 뒤 이관한 경우다.
이관 사유로 정책 근거 부족과 입력 한도 초과 등을 구분한다.
`ANSWER`는 DB에 답변을 저장한 시점이다. 고객에게 전달됐는지는 발송 상태를 별도로 확인한다.

배포 전 기록에는 새 항목을 소급 입력하지 않는다. 결정 전에 중단된 실행에도 빈 값이 있을 수 있다.
공용 대시보드는 인자명만 제공한다. 권한이 있는 운영자는 아래 쿼리에서 실행 ID를 바인딩해
제한된 인자 값을 확인한다. 이메일·전화번호·URL 등은 패턴으로 마스킹하며 자유 문장에 남을 수 있는
개인정보를 고려해 조회 결과를 외부에 공유하지 않는다.

```sql
SELECT c.ordinal, c.tool_name, c.tool_arguments, c.result_code,
       r.decide_result, r.decide_reason, r.outcome AS commit_result, r.reason_code
FROM voc.agent_run r
LEFT JOIN voc.agent_call c ON c.run_id = r.run_id AND c.stage = 'intent'
WHERE r.run_id = $1 ORDER BY c.ordinal;
```

### 공통 설정

기본 조회 범위 1시간(임베딩 30분, 학습/품질 24시간, CI/CD 6시간), 30초 갱신. Prometheus 보관 기간은 기존 6시간이므로 장기간 모델 지표가 필요하면 보관 용량과 기간을 별도로 결정한다. 상태는 현재 시점, 누적 기록은 선택 기간을 구분한다. 요청이 없으면 비율/P95는 미정이며 미수집을 정상 0으로 보정하지 않는다. 활성 Rollout/Intel preview/독립 서비스의 카운터를 합산하지 않는다. 기존 30초 전체 SLO, 비용, 고정 평가셋 및 상담사 수정률은 계측이 완료될 때까지 표시하지 않는다.

`voc_monitor.queue_backlog`는 분류 발행(classification, 기존 호환), 표준화 발행(standardize_publish), 분류 실행(classification_execute), 벡터 인덱스(embedding_index)를 구분한다. 인덱스의 대기 시간은 available_at 기준으로 최초 접수 시간이 아니다. 분류/임베딩 스키마가 없으면 해당 행을 반환하지 않는다. `training_quality`는 DB의 실제 학습 이력과 평가셋을 연결하며 MLflow의 전체 외부 등록 모델 수를 나타내지 않는다. 평가셋 전체 행 수와 헤드별 유효 표본 수를 구분한다.

### 선택적 호스트 상태 수집

Docker/K3d가 설치된 호스트에서 다음 수집기를 주기적으로(30~60초) 실행한다. Docker 소켓이나 kubeconfig를 메트릭 컨테이너에 마운트할 필요가 없다. 호스트에서 읽기 전용 명령으로 얻은 제한된 상태만 원자적으로 쓰고, 기존 exporter가 /data 읽기 전용 마운트에서 읽는다. 120초 이상 오래된 스냅샷 또는 실패한 소스는 미수집 처리한다.

```sh
python3 src/monitoring/runtime_snapshot.py \
  --output .local/collector/data/operations-snapshot.json \
  --release-home "$HOME/.local/share/voc-develop-cd"
```

실제 실행 환경의 노드 이름과 capture 데이터 경로에 맞게 --node 및 --output을 지정한다. 웹 HTTP와 MinIO readiness는 --web-url, --minio-url로 연결하고, --runpod-health는 기존 앱의 Health API만 조회한다. host CPU/RAM/disk, 웹 E2E 지연, MinIO 저장량과 RunPod 상세 성능은 전용 계측 후속 작업이며 이 스냅샷은 Docker running/health, Argo Sync/Health/Operation, Rollout 및 Traefik CR weight, Workflow phase, 학습 namespace Deployment ready, Git 배포 SHA만 수집한다. Intel Rollout weight는 preview 내부 설정으로 전체 사용자 트래픽의 비율이 아니다.

### 마이그레이션 / 되돌리기

배포 전 Grafana API로 기존 JSON 및 비관리 대시보드를 백업한다. 생성기는 기존 6개 파일에서 중복 inference.json, data-quality.json만 제거하고 overview.json과 embedding.json을 생성한다. file provider는 삭제된 **관리 파일**만 자동 정리한다. API로 만든 기존 Intel 추론 화면은 관리 파일이 아니므로 운영자가 백업 후 별도 폴더로 이동한다. 미리보기 역시 별도 UID/폴더를 사용한다. 운영 설치의 로컬 embedding/nav overlay가 v2 JSON을 다시 덮어쓰지 않도록 확인한다. 기존 voc-model-guard 및 pipeline-stage 링크는 유지하고 리니지 테스트를 갱신했다. 롤백은 이전 release 디렉터리의 provisioned 파일과 provider 설정을 복구한다. DB 변경은 읽기 전용 모니터링 뷰에만 한정하며 업무 테이블을 변경하지 않는다.

## AI 추론 데이터 연결

분류·Canary 화면은 분류 워커의 작업과 시도 이력을 `request_id`로 연결한다. 실제 응답 모델과 적용된 감성·카테고리를 티켓 번호별로 표시한다. 합성 검증 문의는 재생으로 집계한다. 분류 테이블을 나중에 설치했다면 `monitor-db`를 다시 실행해 읽기 뷰를 연결한다. [모니터링 스키마](schema.sql)

실채널 PoC에서는 `voc-live-ml` 안의 Prometheus Agent가 두 ClusterIP 서비스의 `/metrics`를 15초마다 읽고 팀 Prometheus의 `/api/v1/write`로 전송한다. 에이전트의 Helm 차트는 [chart](../infra/canary-demo/klue/monitoring/chart)에 있다. `remoteWriteUrl`에는 클러스터에서 접근 가능한 내부 수신 주소를 지정한다. 수신 측 Prometheus는 `--web.enable-remote-write-receiver`를 사용한다. 모델의 수집 결과는 팀 Prometheus에서 `up{job="voc-live-model"}`로 확인한다.

로컬 k3d에서 팀 Compose로 전송할 때는 [수신기 Compose](compose.model-metrics.yaml)를 함께 사용한다. Docker 네트워크에서 수신기에 할당할 빈 IP를 `VOC_MONITOR_BRIDGE_IP`, 송신 노드의 IP 또는 CIDR을 `VOC_MONITOR_NODE_CIDR`로 지정한다. 기본 k3d 네트워크 이름은 `k3d-voc-canary-demo`다. 저장소 루트에서 실행한다.

```sh
docker compose -f compose.yaml -f src/monitoring/compose.monitoring.yaml -f src/monitoring/compose.model-metrics.yaml up -d prometheus model-metrics-receiver
helm upgrade --install voc-model-agent src/infra/canary-demo/klue/monitoring/chart -n voc-live-ml \
  --set-string remoteWriteUrl="http://${VOC_MONITOR_BRIDGE_IP}:9201/api/v1/write"
```

| 읽기 뷰 | 외부 기록에 필요한 값 |
| --- | --- |
| `inference` | 분류·임베딩 API, 운영·재생·고정 평가 구분, 실제 배포 경로와 버전, 시작·종료 시각, 응답시간, 모델 연산시간, 오류 |
| `evaluation` | 동일 검수 평가셋으로 실행한 두 배포의 모델 버전, 감성·카테고리별 Macro-F1과 표본 수 |
| `modification` | 답변한 직원이 본 예측과 답변완료 시점의 감성·카테고리 값, 모델 버전과 완료 시각 |
| `answer_completion` | 수정률의 수집 여부를 판단할 답변완료 시각 |

AI 호출 오류율의 분모는 완료 호출이다. 미완료는 별도로 표시한다. 응답시간은 호출자가 측정하며 연산시간은 모델이 보고한 값만 쓴다. 품질 평가와 재생 요청은 운영 오류율과 응답시간에서 제외한다.

## 확인

~~~bash
python3 src/monitoring/build_dashboards.py
uv run --no-project --python 3.12 --with 'psycopg[binary]==3.3.9' python -m unittest discover -s src/monitoring
curl -fsS http://127.0.0.1:13000/api/health
curl -fsS 'http://127.0.0.1:19090/api/v1/query?query=up'
~~~

접속 상태와 보고 권한을 확인하려면 해당 테스트 프로젝트에서 아래 명령을 실행한다.

~~~bash
docker compose -f compose.yaml -f src/monitoring/compose.monitoring.yaml exec -T postgres \
  psql -X -U voc -d voc -v ON_ERROR_STOP=1 < src/monitoring/smoke.sql
~~~

### Liquid Glass 운영 화면 (Issue #238 후속)

6개 메인 대시보드는 각각 핵심 KPI 6개와 분석 패널 6개로 구성한다.
기존 UID 및 상세 패널 ID를 보존하고 나머지 진단 지표를 접이식 행에 둔다.
문의 처리 단계 상세 UID는 별도로 유지한다. 운영 데이터는 기존 Prometheus 및
읽기 전용 voc_monitor 뷰로 조회하며, 로컬 미리보기의 스냅샷·고객 데이터·자격 증명은 배포하지 않는다.

Grafana 12.3.2에 맞춘 Liquid Glass HTML 템플릿은 해당 이미지 버전에 고정되어 있다.
Grafana 버전 변경 시 기본 템플릿과 비교하고 CSS 및 렌더링 회귀 검증이 필요하다.
Business Charts (volkovlabs-echarts-panel) 7.1.0은 서명 검증을 유지한 채
시작 전 동기 설치한다. 최초 설치 시 Grafana 플러그인 저장소 접근이 필요하며,
unsigned plugin 허용 설정은 사용하지 않는다. 기존 로그인 및 DB 읽기 권한 정책은 유지한다.
배포기는 테마 템플릿을 해당 릴리스 디렉터리에 복사하여 이전 릴리스로 되돌릴 수 있도록 한다.

KPI의 관측 대상 가용률은 Prometheus up의 비율이며 서비스 SLO가 아니다.
설정된 Canary weight와 실제 HTTP 요청 비율을 분리하고, 현재 DB 집계와 선택 기간의
시계열을 구분한다. 미수집이나 표본 부족을 임의의 정상값으로 보정하지 않는다.


### GitHub Actions 및 배포 모니터링

상단의 **06 · CI/CD** 버튼은 기존 조회 기간을 유지한다. 직접 열면 최근 6시간을 표시한다.
[Mac 수집기 설치 및 운영](actions_metrics.md)을 참조한다. 운영 커밋 일치와 웹 응답은
기존 운영 스냅샷에서 조회한다. 두 워크플로의 최근 결과가 서로 다른 커밋에 해당할 수 있으므로
특정 커밋의 게시 여부는 GitHub Actions 링크에서 확인한다.

## Agent Evaluation · 로컬 평가

기존 Grafana에서 `/d/voc-agent-evaluation`을 연다. 평가는 로컬 CLI에서 실행하며
대시보드는 저장된 결과만 읽는다. 실제 배포 버전 및 고객 발송 여부는 별도로 확인한다.

- 평가 마이그레이션과 조회 계정 준비 후 기존 `VOC_MONITOR_DB_HOST`, `VOC_MONITOR_DB_NAME`에
  연결한다. Grafana 런타임에 `EVAL_GRAFANA_PASSWORD`를 Secret으로 주입하고
  `EVAL_GRAFANA_SSLMODE`를 `verify-full`로 지정하고 인증서와 호스트 이름을 준비한다.
  데이터 소스 UID는 `vip-evaluation`이며 `vip_eval_grafana`에는 evaluation 스키마의
  v_evaluation_summary, v_evaluation_metrics, v_evaluation_failures, v_evaluation_cases 조회만 허용한다.
  운영 Grafana는 데이터 소스를 런타임에 주입한다. 기존 설정을 유지하고 grafana/provisioning/datasources/evaluation.yml을 /etc/grafana/provisioning/datasources/evaluation.yml에 읽기 전용으로 마운트한다.
- 기준 환경 선택 표에서 데이터셋, 정책과 Judge를 확인한 뒤 빈 원을 누른다. 환경을 바꾸면
  비교 선택이 해제되고 새 환경에서 비교 가능한 최신 전체 평가가 우선 선택된다.
  기준 모델 선택 표에는 해당 환경의 모든 실행이 표시된다. 미완료와 중단 기록도 평가 횟수에 포함된다.
  원하는 실행의 빈 원을 누르면 해당 실행의 지표와 사례가 표시된다. Agent 로직의 `*`는
  평가 당시 Git 커밋에 포함되지 않은 변경이 있었음을 뜻한다.
- 하단 평가 비교에서 모델과 평가 환경 열을 필터링하고 빈 원을 누른다. 초록색은 기준 모델, 파란색은 비교 모델이다.
  다른 환경은 구성 차이만 보여준다. 같은 환경에서 20건을 전부 채점한 서로 다른 전체 평가끼리만
  성능과 사례를 비교한다. 달성률 차이는 기준 모델 달성률에서 비교 모델 달성률을 뺀 값이다.
  조회 기간은 추이에 적용된다. 링크를 공유할 때 환경과 실행 ID를 유지한다.
- 시스템 프롬프트는 `System Prompt v0.1`, `System Prompt v1.0`처럼 주 버전과 부 버전으로 표기한다.
  새 버전은 `evaluation_dashboard.py`의 `SYSTEM_PROMPT_VERSIONS`에 프롬프트 묶음의 전체
  `prompt_hash`와 버전 번호를 추가하고 대시보드를 다시 생성한다. 기존 번호를 재사용하지 않는다.
  등록되지 않은 해시는 미등록으로 표시한다.
- 도구 설명과 도구 스키마는 실행 당시의 전체 `code_hash`로 조회한다. 도구 정의와
  도메인 상수를 확인한 후 `TOOL_VERSIONS`에 (설명 버전, 스키마 버전) 순서로 등록한다.
  다른 코드 변경으로 해시가 바뀌어도 확인 전까지 두 버전 모두 미등록으로 표시된다.
- 전체 사례에서 결과별 건수를 누르면 목록을 필터링한다. 사례 ID를 누르면 상단에서 선택한 환경·모델·평가 일시의 응대만 열린다.
  두 실행을 함께 확인하려면 평가 비교에서 비교 모델을 선택하고 사례별 응대 비교의 ID를 누른다.
  상세 표의 항목을 누르면 전체 비교 목록으로 돌아간다. 승인된 완료 실행의 합성 데이터만
  검토 후 공개한다. 자동 가림은 보조 수단이며 상세 승인 전에 원문과 평가 사유를 검토한다.
- 생성기 수정 후 src/monitoring에서 `python build_dashboards.py`와
  `python -m unittest discover`를 실행한다. 저장소 루트에서 격리된 vip_upgrade_ci를
  EVALUATION_TEST_DSN으로 지정해 `python -m unittest evaluation.agent.tests.test_dashboard`를 실행한다.
