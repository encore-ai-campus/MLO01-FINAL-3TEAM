# Feature Store API 다이어그램

Feature Store는 운영 서버가 보내는 정제 본문을 Online Redis에 저장한 뒤 같은 HTTP 응답으로 피처 키를 반환합니다. 실제 추론에 사용한 피처는 PostgreSQL에 복사합니다. `event_id`는 감성 분석 대상 고객 메시지 한 건을 가리킵니다.

| API | 호출 주체 | 목적 |
| --- | --- | --- |
| `POST /feature-requests` | 운영 서버 | VoC 한 건을 Online에 저장하고 키 반환 |
| `GET /features/{feature_key}` | 추론 서버 | 피처 키로 Online 피처 조회 |
| `POST /offline-features/query` | 학습 데이터 준비 작업 | Offline 피처 묶음 조회 |
| `POST /features/{feature_key}/offline-copy` | 운영 서버 | 추론에 실제 사용한 피처 보관 |

네 API는 내부 서비스 자격 증명을 `Authorization: Bearer <token>` 헤더로 받습니다. 예시의 시각은 시간대가 포함된 ISO 8601 형식입니다.

## 1. 피처 생성 요청

### POST /feature-requests

```mermaid
sequenceDiagram
    participant C as 운영 서버
    participant F as Feature Store API
    participant P as 작업 기록 PostgreSQL
    participant R as Online Redis
    C->>F: 요청 ID, 메시지 ID, 정제 본문, 릴리스, 기준 시각
    F->>P: 요청 ID와 본문 기록
    F->>R: 피처 키로 본문 저장
    alt 저장 성공
        R-->>F: 저장 성공
        F->>P: Online 저장 완료 기록
        F-->>C: 200 OK와 요청 ID, 피처 키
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

같은 ID와 같은 값을 다시 보내면 같은 피처 키를 반환합니다. 같은 ID에 다른 값을 보내거나 새 요청에 활성 릴리스 이외의 버전을 보내면 `409 Conflict`를 반환합니다.

## 2. Online 피처 조회

### GET /features/{feature_key}

```mermaid
sequenceDiagram
    participant C as 운영 서버
    participant M as 감성 추론 서버
    participant F as Feature Store API
    participant R as Online Redis
    C->>M: 요청 ID와 피처 키로 감성 분석 요청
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

값이 없으면 `404 Not Found`, 저장소에 연결할 수 없으면 `503 Service Unavailable`를 반환합니다. 추론 서버는 첫 요청을 포함해 최대 네 번 조회합니다.

## 3. Offline 피처 묶음 조회

### POST /offline-features/query

```mermaid
sequenceDiagram
    participant A as Argo 데이터 준비 작업
    participant D as 운영 DB
    participant F as Feature Store API
    participant P as Offline PostgreSQL
    A->>D: 기준 시각까지 확정한 정답과 연결된 피처 키 조회
    D-->>A: 정답과 피처 키
    A->>F: POST /offline-features/query
    F->>P: 키 또는 메시지와 기준 시각으로 일괄 조회
    P-->>F: 일치하는 피처
    F-->>A: 200 OK와 요청 순서에 맞춘 결과
    A->>A: 피처와 정답을 연결해 학습셋 준비
```

키로 조회하는 요청 예시

```json
{
  "feature_keys": [
    "00000000-0000-4000-8000-000000000001",
    "00000000-0000-4000-8000-000000000002"
  ]
}
```

키가 없으면 `items`에 `event_id`, `body_version`, `release_id`, `as_of_at`을 넣습니다. 피처 시간이 `as_of_at` 이전이거나 같고 메시지·본문·릴리스가 맞는 값 중 가장 최근 값을 반환합니다. 한 요청은 최대 250건입니다. 응답의 `items`는 키 목록의 결과, 항목 목록의 결과 순서로 구성됩니다. 조회하지 못한 자리에는 `null`이 들어 있습니다.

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

화면에서 고른 학습 기준 시각은 운영 DB에서 정답을 읽는 데 사용합니다. Offline 조회의 `as_of_at`은 메시지별 피처 기준 시각입니다.

기존 데이터는 메시지와 시각으로 먼저 조회합니다. 연결된 피처 키가 없고 Feature Store에서도 값을 찾지 못한 과거 데이터는 기존 Feast 조회로 읽습니다.

## 4. Offline 복사 요청

### POST /features/{feature_key}/offline-copy

```mermaid
sequenceDiagram
    participant C as 운영 서버
    participant D as 운영 DB
    participant F as Feature Store API
    participant P as Feature Store PostgreSQL
    C->>D: 추론 성공과 사용한 피처 키를 저장
    C->>F: POST /features/{feature_key}/offline-copy
    F->>P: Online 저장 완료 기록에서 같은 키와 값을 Offline에 저장
    P-->>F: 저장 또는 기존 복사 확인
    F-->>C: 200 OK와 피처 키
    C->>D: 복사 완료 기록
```

경로에 실제 추론에 사용한 피처 키를 넣고 요청 body는 비웁니다. 같은 키로 복사를 다시 요청해도 Offline에는 한 건을 보관합니다. 아직 준비된 피처가 없으면 `404 Not Found`를 반환합니다.

`200 OK` 응답 예시

```json
{"feature_key": "00000000-0000-4000-8000-000000000001"}
```

## 배포 연결

- [Kubernetes 리소스](../../src/infra/feature-store/b02.yaml)는 Feature Store API와 스키마 준비 작업을 실행합니다. PostgreSQL과 Online Redis가 있어야 합니다.
- `voc-feature-store` Secret에 `FEATURE_STORE_DATABASE_URL`, `FEATURE_STORE_ONLINE_REDIS_URL`, `FEATURE_STORE_TOKEN`, `FEATURE_STORE_RELEASE_ID`를 설정합니다. 현재 릴리스는 `body-v1`입니다.
- 운영 서버와 추론 서버의 Helm 값 `featureStoreSecret`에 URL·토큰·릴리스 ID를 담은 Secret 이름을 지정합니다. 학습 작업은 `voc-training-env`에서 같은 이름의 설정값을 읽습니다. 키 이름은 `FEATURE_STORE_URL`, `FEATURE_STORE_TOKEN`, `FEATURE_STORE_RELEASE_ID`입니다.
