# 운영 워커와 추론 경로 복원

`render_serving.py`는 기존 Deployment의 일부 필드만 바꾸는 전략적 병합 패치와 카테고리 ConfigMap을 출력한다. 클러스터에 접속하거나 인증 정보를 읽지 않는다. 새 클러스터의 전체 설치에는 사용할 수 없다.

## 배포 원본

- 분리형 웹은 `src/infra/registry/promote_web.py`에서 웹 컨테이너의 CPU 요청량을 750m로 설정한다. 나머지 워커의 자원 설정은 유지한다. CPU 제한은 추가하지 않는다.
- 임베딩 게이트웨이는 자동 승격을 사용하는 경우 `embedding_gateway.py`가 내부 주소를 함께 관리한다. 기존 수동 배포에는 아래 embedding 패치를 사용한다. 대상은 기존 embedding-api 서비스다. 모델 제공자와 버전은 건드리지 않는다.
- 분류 워커의 Helm 기본 주소는 클러스터 절대 도메인명이다. 복제본이 2개면 동일 리비전을 노드별로 분산한다. 기존 수동 배포의 sentiment 패치는 서버 풀 3대에 필요한 로컬 이미지가 모두 준비된 환경을 대상으로 한다. Stable과 Intel 미리보기 URL을 함께 갱신하며 트래픽 비중은 유지한다.
- 배정 워커는 웹과 같은 검증된 이미지를 사용한다. 이미지 교체는 별도 절차로 진행한다. 기존 단일 복제본, Recreate 전략, 회사 범위, 정책과 실행 명령을 유지한다.

## 변경 확인

저장소 루트에서 운영 컨텍스트와 대상의 최근 리비전을 확인한다. 각 명령은 서버에서 변경 내용을 검증한다. 실제 반영은 대상별로 결과를 검토한 뒤 해당 명령의 `--dry-run=server`만 제거한다. 동시에 다른 배포가 진행 중이면 현재 리비전을 재확인한다.

```sh
set -eu
render=src/infra/web-delivery/render_serving.py
image=$(kubectl -n voc-live get deploy web -o jsonpath='{.spec.template.spec.containers[?(@.name=="web")].image}')
kubectl -n voc-live patch deploy assign --type=strategic --dry-run=server \
  -p "$(python3 "$render" assign --image "$image")"
kubectl -n voc-live-ml patch deploy voc-live-classification-worker --type=strategic --dry-run=server \
  -p "$(python3 "$render" sentiment)"
kubectl -n voc-live patch deploy ticket-embeddings --type=strategic --dry-run=server \
  -p "$(python3 "$render" embedding)"
```

배정 워커는 미매핑 대기 건수와 대상 이미지의 Django 검사를 먼저 확인한다. 기존 `assign_classified_tickets` 명령이 있는 컨테이너 이름은 assign이다. 분류기는 두 노드의 Ready 상태와 Traefik의 `/v1/predict` 응답을 확인한다. 임베딩은 게이트웨이의 `/healthz`와 합성 문의의 1,024차원 벡터 반환을 확인한다. 단일 게이트웨이가 Recreate 전략이라면 기존 요청이 종료되는 교체 구간을 고려한다.

## 기존 카테고리 이미지

백엔드와 전용 인증서, 사설 주소 설정은 [카테고리 배포 안내](../../ml/serving/CATEGORY_AWS.md)를 따른다. 기존 운영 이미지에서 파일을 마운트하는 경우 아래 두 명령을 순서대로 사용한다. 첫 번째 명령을 실제 반영한 후 두 번째 패치를 적용한다. ConfigMap 이름에는 모듈 SHA-256 앞 12자리가 들어간다. 동일 이름의 ConfigMap은 내용이 같은지 확인하고 재사용한다.

```sh
render=src/infra/web-delivery/render_serving.py
python3 "$render" category-config | kubectl -n voc-live-ml apply --dry-run=server -f -
kubectl -n voc-live-ml patch deploy voc-live-classification-klue-v1 --type=strategic --dry-run=server \
  -p "$(python3 "$render" category)"
```

이 패치는 category-code 마운트만 관리한다. 다른 모델과 연동된 환경에서는 기존 MODEL_BACKEND, 추가 마운트와 hostAliases를 유지한다. 변경 후 분류기 모듈 해시와 실제 처리 로그를 확인한다. 이전 ConfigMap은 복구가 끝날 때까지 보존한다.

## 복구

대상별 `kubectl rollout status`와 재시작 횟수를 확인한다. 문제가 있으면 변경 직전에 확인한 정상 리비전으로 해당 Deployment만 되돌린다. 다른 변경이 섞였으면 전체 리비전을 되돌리기 전에 해당 필드만 비교한다. 웹과 자동 승격되는 항목은 원본의 수정 또는 복구도 함께 진행한다. DB 마이그레이션은 없다.
