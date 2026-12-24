# 카테고리 분류에 AWS Gemma 4 적용

기존 Intel KLUE를 메모리에 유지한다. 한국 시간 평일 13시부터 18시 전까지 카테고리 요청 한 건에만 전용 시스템 지침과 후보를 전달한다. 이 모듈은 인스턴스를 시작하거나 운영 일정을 고치지 않는다. 감성·임베딩, 요약·순화는 각자 기존 경로를 유지한다.

## 분류와 배정

- 도메인별 MODEL_DOMAIN_MAP의 업무 코드만 허용한다. 문의 본문을 사용자 메시지에 담고 티켓 ID, 담당자와 부서 정보는 별도 전송하지 않는다. 도메인이 없거나 점수 임계값이 설정된 경우, 고객 특성이 필요하거나 4,000자를 초과하는 경우 기존 분류기를 사용한다.
- 유효한 null은 판단 보류다. 응답 오류·허용되지 않은 코드·타임아웃은 CPU로 전환한다. AWS 대기는 요청당 최대 1.7초이며 CPU 시간은 별도다. 프로세스당 원격 요청은 하나만 허용한다. 실패하면 CPU로 전환하고 2·4·8·16·30초 순서로 재시도 대기를 늘린다. 성공하면 대기를 초기화한다. 지연 응답은 폐기한다.
- 기존 분류 워커는 결과를 도메인별 카테고리 ID로 변환한다. 팀 매핑이 없으면 자동 분류에 성공한 미배정 문의만 회사 내 가용 정책으로 배정을 시도한다. 여유가 없으면 no_team_mapping 사유를 유지한다. 모델은 담당자를 지정하지 않는다. 기존 담당자, 수동 분류와 배정 정책을 유지한다.
- 모델 서비스의 model_version은 워커와 합의한 배포 버전이다. 실제 처리 경로는 kind=category 로그의 backend로 구분한다. GPU 결과에 CPU 점수를 대신 기록하지 않는다.

## 워밍업과 자동 복구

- 카테고리 모델을 로드하면 백그라운드에서 1초 간격으로 한국 시각과 복구 시점을 확인한다. 평일 13~18시에는 매일 첫 사용 전에 도메인별로 서로 다른 분류 스키마를 모아 각 스키마에 합성 배송 문의를 한 번 보낸다. 영업시간 중 Pod를 시작한 경우에도 같은 과정을 거친다.
- 워밍업은 별도 연결에서 소켓 타임아웃 12초로 실행하며 일반 요청의 1.7초 대기 한도와 분리한다. 승인된 모델, 생성 종료 사유와 JSON 코드 검증을 모두 통과해야 원격 분류를 시작한다. 정상적인 판단 보류도 유효한 응답이다. GPU가 아직 시작 중이면 CPU 처리를 유지하고 합성 요청으로 준비 여부를 다시 확인한다.
- 워밍업 중이거나 재시도 대기 중인 경우 고객 요청을 보관하거나 재전송하지 않는다. 평일 가동 시간 중 GPU만 다시 시작해서 기존 연결이 끊기는 경우 첫 실패가 복구 절차를 시작한다. 매초 추론을 호출하지 않는다.
- 분류 API의 `/metrics`에서 `voc_category_route_seconds_count`와 `voc_category_route_seconds_sum`을 확인한다. `operation="warmup"`은 합성 요청 묶음, `operation="route"`는 실시간 경로 결정이다. 경과 시간은 CPU 연산을 시작하기 전까지다. 지표에는 사유와 작업 구분만 넣는다.
- `stage=category_route` 로그의 `trace_id`로 최종 `kind=category backend=...` 기록과 대조한다. `timeout`, `http_error`, `connection`, `tls`, `configuration`, `invalid_response`는 호출 실패이며 `backoff`, `busy`, `warming`은 요청을 보내지 않은 사유다. `outside_window` 등 정책에 따른 CPU 처리는 장애 전환율에서 분리한다.

## 배포 순서

1. 병합한 이미지의 서버 코드에 category_gemma.py가 포함돼 있는지 확인한다. 기존 baked KLUE 가중치와 도메인 파일을 유지한다. 기존 운영 이미지에 이 파일이 없다면 [운영 설정 복원 절차](../../infra/web-delivery/SERVING.md)에 따라 병합된 모듈을 읽기 전용으로 마운트한다. 이미지에 포함된 경우 이전 마운트가 최신 모듈을 가리지 않는지 확인한다.
2. voc-live-ml에 카테고리 서비스 전용 Secret vip-category-aws-gpu를 준비한다. host, api-key, ca.crt에는 기존 AWS 추론 서비스의 Tailscale 호스트, 추론 인증키와 신뢰할 CA를 지정한다. 실제 값은 저장소에 넣지 않는다. DNS, HTTPS와 GPU 접근 허용 범위를 확인한다. 설정이 없으면 CPU 경로만 사용한다.
3. 전용 klue 컨테이너에서만 아래 패치를 검토한다. 운영 Deployment가 Recreate라면 교체 중 중단이 발생할 수 있으므로 여유 자원과 별도 복제본을 먼저 확보한다. 변경 전 리비전을 기록한다.

```sh
kubectl -n voc-live-ml patch deployment voc-live-classification-klue-v1 --type=strategic --patch-file src/ml/serving/category-aws.patch.yaml --dry-run=server -o name
```

4. 검토를 마치면 같은 명령에서 --dry-run=server를 제거해 반영한다. 평일 운영 시간에 비식별 합성 문의로 backend=aws_gpu를 확인한다. 장애 모의는 격리 환경에서 실행한다. 기존 KLUE와 동일 검증셋의 macro F1, 판단 보류율, 응답 P95를 비교한다.
5. 복구 시 VIP_CATEGORY_ENABLED를 0으로 설정하거나 이전 정상 리비전으로 복구한다. DB 마이그레이션은 없다.

## 로컬 검증

```sh
cd src/ml/serving
python3 -B -m unittest -v test_category_gemma
```
