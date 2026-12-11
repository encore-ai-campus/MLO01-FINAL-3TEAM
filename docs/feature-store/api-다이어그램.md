# Feature Store API 다이어그램

Feature Store는 정제된 본문을 받아 피처 생성 단계를 실행합니다. `body-v1`은 받은 본문을 `body` 피처로 그대로 저장합니다. Online ScyllaDB에 저장한 뒤 같은 HTTP 응답으로 피처 키를 반환합니다. 성공한 추론에서 사용한 피처는 Offline PostgreSQL에 복사합니다.

| API | 호출 주체 | 목적 |
| --- | --- | --- |
| `POST /feature-requests` | 운영 서버 | VoC 한 건을 Online에 저장하고 키 반환 |
| `GET /features/{feature_key}` | 추론 서버 | 피처 키로 Online 피처 조회 |
| `GET /offline-features` | 학습 데이터 준비 작업 | Offline 피처 묶음 조회 |
| `POST /features/{feature_key}/offline-copy` | 운영 서버 | 추론에 실제 사용한 피처 보관 |

호출하는 내부 서비스는 미리 설정한 토큰을 `Authorization: Bearer <token>` 헤더에 넣습니다. 토큰이 없거나 일치하지 않으면 API는 `401 Unauthorized`를 반환합니다. 예시의 시각은 시간대가 포함된 ISO 8601 형식입니다.

## 1. 피처 생성 요청

### POST /feature-requests

```mermaid
sequenceDiagram
    participant C as 운영 서버
    participant F as Feature Store API
    participant R as Online ScyllaDB
    C->>F: 요청 ID, 메시지 ID, 정제된 본문과 버전, 릴리스, 접수 시각
    F->>F: 피처 생성 단계에서 body 구성
    F->>R: 활성 릴리스의 새 키는 조건부 저장, 기존 키는 값 확인
    alt 첫 저장 또는 같은 요청 재시도
        R-->>F: 새 값 저장 또는 기존 값 반환
        F-->>C: 200 OK와 요청 ID, 피처 키
    else 다른 입력 또는 활성 릴리스가 아닌 새 요청
        F-->>C: 409 Conflict
    else 저장소 장애
        F-->>C: 503 Service Unavailable
        Note over C,F: 운영 서버가 같은 요청 ID와 입력으로 다시 요청
    end
```

요청 예시

```json
{
  "request_id": "00000000-0000-4000-8000-000000000001",
  "event_id": "00000000-0000-4000-8000-000000000010",
  "body_version": 1,
  "release_id": "body-v1",
  "as_of_at": "2026-12-09T10:00:00+09:00",
  "model_text": "배송이 늦어요."
}
```

`200 OK` 응답 예시

```json
{
  "request_id": "00000000-0000-4000-8000-000000000001",
  "feature_key": "00000000-0000-4000-8000-000000000001"
}
```

`event_id`는 감성 분석 대상 고객 메시지 한 건의 ID입니다. `request_id`는 생성 요청을 구분하는 ID이며 현재 피처 키로도 사용합니다. `as_of_at`은 운영 DB에 기록한 VoC 접수 시각입니다. 이 예시에서는 API 호출이 늦어져도 오전 10시를 그대로 보냅니다. 첫 문의에 폼 제목이 있으면 운영 서버가 기존 입력 규칙에 따라 제목과 본문을 줄바꿈으로 연결해 `model_text`로 보낼 수 있습니다.

같은 `request_id`에 같은 입력을 다시 보내면 처음 저장한 피처 키를 반환합니다. 이미 저장된 요청 ID에 본문, 메시지 ID, 본문 버전, 릴리스 또는 기준 시각이 다르면 `409 Conflict`를 반환합니다. 새 요청에 활성 릴리스 이외의 버전을 보내는 경우에도 `409`를 반환합니다. 유효하지 않은 UUID, JSON 정수가 아닌 본문 버전, 시간대가 빠진 기준 시각, 공백뿐이거나 NUL 문자를 포함한 본문은 `422`를 반환합니다.

새 정제 규칙이나 숫자 피처가 생기면 같은 생성 단계에서 계산하고 Online에 저장합니다. 이때 저장 스키마와 API 응답의 `features`, 추론·학습의 입력 처리도 모델과 같은 릴리스에서 변경합니다.

## 2. Online 피처 조회

### GET /features/{feature_key}

```mermaid
sequenceDiagram
    participant C as 운영 서버
    participant M as 감성 추론 서버
    participant F as Feature Store API
    participant R as Online ScyllaDB
    C->>M: 요청 ID, 피처 키와 피처 릴리스로 감성 분석 요청
    M->>F: GET /features/{feature_key}
    F->>R: 피처 키로 저장값 조회
    R-->>F: 피처 값
    F-->>M: 200 OK와 피처
    M-->>C: 감성 결과와 실제 모델 버전
```

경로의 `feature_key`는 생성 API 응답에서 받습니다. 요청 body는 비웁니다.

`200 OK` 응답 예시

```json
{
  "feature_key": "00000000-0000-4000-8000-000000000001",
  "event_id": "00000000-0000-4000-8000-000000000010",
  "body_version": 1,
  "release_id": "body-v1",
  "as_of_at": "2026-12-09T01:00:00+00:00",
  "features": {"body": "배송이 늦어요."}
}
```

값이 없으면 `404 Not Found`, 저장소에 연결할 수 없으면 `503 Service Unavailable`를 반환합니다. 추론 요청 한 번 안에서 다시 시도할 수 있는 오류는 첫 조회를 포함해 최대 네 번 조회합니다. 그 호출에서 피처를 읽지 못하면 추론 서버가 `503`을 반환합니다. 운영 서버는 기존 추론 재시도 정책을 적용한 뒤 최종 실패를 기록합니다.

## 3. Offline 피처 묶음 조회

### GET /offline-features

```mermaid
sequenceDiagram
    participant A as Argo 데이터 준비 작업
    participant D as 운영 DB
    participant F as Feature Store API
    participant P as Offline PostgreSQL
    A->>D: 학습 기준 시각까지 확정한 정답과 피처 키 조회
    D-->>A: 피처 스냅샷과 레이블 종류별 최신 정답, 피처 키, 메시지 식별 정보
    A->>F: GET /offline-features와 URL 조회 조건
    F->>P: 키 또는 메시지와 기준 시각으로 일괄 조회
    P-->>F: 일치하는 피처
    F-->>A: 200 OK와 요청 순서에 맞춘 결과
    A->>A: 정답과 피처를 연결하고 고정 평가 티켓을 제외
```

키로 조회하는 요청 예시

```http
GET /offline-features?feature_key=00000000-0000-4000-8000-000000000001&feature_key=00000000-0000-4000-8000-000000000002
```

저장된 피처의 키를 모르면 `event_id`, `body_version`, `as_of_at`을 같은 순서로 넣어 자체 Offline Store에서 찾습니다. 한 묶음에는 공통 `release_id`를 한 번 넣습니다. Feature Store는 각 항목의 조회 기준 시각 이하인 피처 `as_of_at` 중 가장 최근 값을 찾습니다. PostgreSQL에 복사한 시간은 이 비교에 사용하지 않습니다.

```http
GET /offline-features?event_id=00000000-0000-4000-8000-000000000010&body_version=1&as_of_at=2026-12-09T01%3A00%3A00Z&release_id=body-v1
```

한 요청에 키와 메시지 기준 조회를 합쳐 1~25건을 넣습니다. 요청이 비어 있거나, 조건 개수가 맞지 않거나, 한도를 넘으면 `422`입니다. 응답은 키 조회 결과가 먼저 나오고, 그 뒤 메시지 기준 결과가 이어집니다. 각 부분의 요청 순서를 유지하며 찾지 못한 자리에는 `null`이 들어 있습니다.

첫 번째 요청만 찾은 경우의 응답 예시입니다. 피처의 형식은 Online 조회와 같습니다.

```json
{
  "items": [
    {
      "feature_key": "00000000-0000-4000-8000-000000000001",
      "event_id": "00000000-0000-4000-8000-000000000010",
      "body_version": 1,
      "release_id": "body-v1",
      "as_of_at": "2026-12-09T01:00:00+00:00",
      "features": {"body": "배송이 늦어요."}
    },
    null
  ]
}
```

화면에서 고른 학습 기준 시각은 운영 DB에서 정답을 읽는 데 사용합니다. Offline 조회의 `as_of_at`은 메시지별 피처 기준 시각입니다. 현재 운영 학습 정답은 검수 근거와 연결된 상담사의 첫 답변 발송이 성공한 때 수집됩니다. 감성 수정 즉시 학습 정답을 확정하는 기능은 후속 구현입니다.

현재 학습 준비 코드에는 피처 키가 없는 옛 문의의 값을 이 API에서 찾지 못했을 때 Feast로 조회하는 경로가 남아 있습니다. 최종 학습 경로는 현재 릴리스의 Offline 피처와 연결할 수 있는 문의를 사용하며 Feast 경로는 단계적으로 제거합니다.

## 4. Offline 복사 요청

### POST /features/{feature_key}/offline-copy

```mermaid
sequenceDiagram
    participant C as 운영 서버
    participant D as 운영 DB
    participant F as Feature Store API
    participant S as Online ScyllaDB
    participant P as Offline PostgreSQL
    C->>D: 추론 성공과 사용한 피처 키를 저장
    C->>F: POST /features/{feature_key}/offline-copy
    F->>P: 복사 완료 여부 조회
    alt 첫 복사
        F->>S: 같은 키로 실제 사용한 피처 조회
        S-->>F: 피처 값
        F->>P: 그 키와 값으로 Offline 저장
    else 이미 복사한 키
        P-->>F: 기존 Offline 행 확인
    end
    F-->>C: 200 OK와 피처 키
    C->>D: 복사 완료 기록
```

경로에 실제 추론에 사용한 피처 키를 넣고 요청 body는 비웁니다. 같은 키로 복사를 다시 요청해도 Offline에는 한 건을 보관합니다. 복사는 끝났는데 응답이 끊겼다면, 다음 요청에서 Offline의 기존 행을 확인하고 바로 `200 OK`를 반환합니다. 이미 복사한 키는 Online을 다시 읽을 필요가 없습니다. Online과 Offline 양쪽에 키가 없으면 `404 Not Found`를 반환합니다. 저장소 장애로 복사하지 못하면 `503`을 반환하며, 운영 서버가 같은 키로 다시 요청합니다.

`200 OK` 응답 예시

```json
{"feature_key": "00000000-0000-4000-8000-000000000001"}
```

## 배포 연결

- [Kubernetes 리소스](../../src/infra/feature-store/b02.yaml)는 Feature Store API와 스키마 준비 작업을 실행합니다. Offline PostgreSQL과 Online ScyllaDB가 있어야 합니다. 저장소 루트에서 `docker build -t voc-feature-store:scylladb src/feature_store`로 이미지를 만들고 Kubernetes 노드에서 이 이미지를 사용할 수 있게 준비합니다.
- ScyllaDB에 `feature_store` 키스페이스를 준비합니다. 아래 예시는 ScyllaDB 6.2.3의 3노드 구성입니다. 실제 데이터 센터 이름에 맞춰 설정합니다. 읽기·쓰기는 세 복제본 중 두 곳의 응답을 사용합니다. ScyllaDB 6.2.3에서는 조건부 쓰기를 사용하기 위해 이 키스페이스의 Tablets를 끕니다. [ScyllaDB 키스페이스 설정](https://docs.scylladb.com/manual/stable/architecture/tablets.html#limitations-and-unsupported-features)

```sql
CREATE KEYSPACE IF NOT EXISTS feature_store
WITH replication = {'class': 'NetworkTopologyStrategy', 'datacenter1': 3}
AND tablets = {'enabled': false};
```

- `voc-feature-store` Secret에 `FEATURE_STORE_DATABASE_URL`, `FEATURE_STORE_SCYLLA_HOSTS`, `FEATURE_STORE_TOKEN`, `FEATURE_STORE_RELEASE_ID`를 설정합니다. 여러 ScyllaDB 주소는 쉼표로 구분합니다. CQL 포트 기본값은 `9042`이며 `FEATURE_STORE_SCYLLA_PORT`로 지정할 수 있습니다. 인증이 켜져 있으면 `FEATURE_STORE_SCYLLA_USERNAME`과 `FEATURE_STORE_SCYLLA_PASSWORD`를 함께 넣습니다. 스키마 준비 계정에는 이 키스페이스에 테이블을 만들 권한이 필요합니다.
- 운영 서버와 추론 서버의 Helm 값 `featureStoreSecret`에 URL·토큰·릴리스 ID를 담은 Secret 이름을 지정합니다. 학습 작업은 `voc-training-env`에서 같은 이름의 설정값을 읽습니다. 키 이름은 `FEATURE_STORE_URL`, `FEATURE_STORE_TOKEN`, `FEATURE_STORE_RELEASE_ID`입니다. 현재 릴리스는 `body-v1`입니다.

### 기존 환경을 전환할 때

실행 중인 학습 데이터 준비를 마친 뒤 이전 Feature Store API의 새 요청 접수를 중단합니다. 새 이미지의 스키마 준비를 실행하고, 학습 준비 이미지도 GET 조회를 사용하는 버전으로 교체합니다. 준비 작업은 기존 PostgreSQL 요청을 같은 피처 키로 ScyllaDB에 옮깁니다. 이전에 저장을 마치지 못한 요청도 같은 입력으로 Online 저장을 마칩니다. Offline 복사는 기존처럼 운영 서버가 추론 성공을 기록한 뒤 요청합니다. 이관을 마치면 Offline 테이블과 이전 요청 테이블의 참조를 해제합니다. 기존 행은 보존하며 키가 겹치고 값이 다르면 전환을 중단합니다.

이전 Redis 환경으로 돌아갈 때는 Feature Store API와 학습 준비를 함께 되돌립니다. 새 API가 저장 성공을 반환한 키 중 이전 저장소에 없는 키가 있다면, 먼저 이 키들을 옮기고 이전 API의 조회와 복사를 확인합니다.

ScyllaDB는 복사를 재시도할 수 있도록 Online 피처를 보관합니다. 현재 Online 피처에는 자동 만료를 설정하지 않습니다.
