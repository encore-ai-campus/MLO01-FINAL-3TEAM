# V.I.P 감성·임베딩 GPU 우선 처리

평일 한국 시간 13시부터 18시 직전까지 감성 모델과 Qwen3 임베딩을 24GB GPU 한 장에 올린다. 첫 설정은 비활성 상태다. 기존 카테고리 분류, AWS Gemma, 다른 RunPod 엔드포인트는 대상에서 제외한다.

## 처리 순서

1. 기존 모델 서비스가 인증된 클러스터 내부 게이트웨이에 요청한다. 게이트웨이는 운영 시간과 체크포인트 버전을 확인한다. 원격 추론을 사용할 수 없으면 기존 프로세스가 같은 요청을 CPU로 계산한다.
2. 준비된 워커가 없으면 현재 요청을 CPU로 처리하고, 별도로 준비 확인 작업 하나를 보낸다. 워커는 두 모델을 로드하고 Tailscale에 연결해야 준비 상태를 회신할 수 있다. 준비 확인에 응답이 없으면 30초가 지난 뒤 다음 요청에서 재시도한다. 준비 상태는 성공 후 45초 동안 유효하다. 성공한 추론도 이 시간을 갱신한다. 평일 13시가 되어도 첫 요청 전까지 GPU를 미리 켜지 않는다.
3. RunPod 공개 큐에는 일회용 난수만 보낸다. 워커가 사용자 공간 Tailscale을 거쳐 게이트웨이에서 원문을 한 번 읽고 결과를 반환한다. 워커 프로세스는 원문을 처리하므로 클라우드 처리 허용 범위를 배포 전에 확인한다. 게이트웨이는 요청 종료 시 메모리에서 입력을 지우고 늦은 결과는 폐기한다.
4. GPU 시도는 감성 1건과 임베딩 1건까지 동시에 허용한다. 같은 유형이 이미 처리 중이면 CPU가 맡는다. 게이트웨이 연결 제한은 200ms, 워커 응답 예산은 1.5초다. DNS 조회와 연결, 워커 대기, 응답 수신을 합친 클라이언트 전체 대기 제한은 1.7초다. 정책 검색은 각각 400ms와 450ms로 줄인다. 워커 응답 실패 후 해당 모델은 30초간 CPU로 보낸다. 클라이언트 제한에는 CPU 연산 시간이 포함되지 않는다. 기존 요청 기한을 초과하는 긴 입력은 별도로 관찰한다.
5. 게이트웨이는 RunPod 제출용 HTTPS 연결을 스레드별로 재사용한다. 워커도 입력 조회와 결과 전송에 같은 연결을 쓴다. 제출 결과가 불분명한 작업은 다시 보내지 않는다.
6. 예약 작업은 5분마다 설정을 확인한다. 평일 운영 시간에는 최소 0, 최대 1, 그 외에는 모두 0이다. 유휴 종료 시간 60초는 마지막 작업이 끝난 뒤 워커를 유지하는 시간이다. 18시부터 게이트웨이가 새 요청을 차단한다. 실행 중인 작업과 제어 API 장애 때문에 실제 워커 종료는 늦어질 수 있다. 한 작업에서 약 9초 간격으로 최대 8번 워커 수를 확인한다. 계속 남아 있거나 상태를 확인할 수 없으면 예약 작업이 실패하고 재시도한다.

## 감성·임베딩 단일 작업

- 두 서비스는 기존 API를 각각 호출한다. 게이트웨이는 첫 요청을 즉시 큐에 넣고 워커가 입력을 조회하기 전까지 도착하는 다른 종류의 요청을 같은 작업에 합친다. 추가 대기 시간은 없다. 두 요청의 종료 시각은 먼저 들어온 요청의 1.5초 기한을 따른다.
- 결합 기준은 단건 감성과 단건 티켓 임베딩의 전체 입력 문자열 일치다. 티켓 ID는 게이트웨이에 전달되지 않는다. 제목, 본문 또는 전처리 결과가 다르거나 입력 조회가 끝난 경우 각각 처리한다. 정책 문서, 검색 쿼리, 다건 임베딩도 별도로 처리한다.
- 준비 확인에서 워커가 `X-VIP-Ticket-Pair` 헤더로 지원을 알린 경우에만 결합한다. 공개 큐에는 일회용 난수 하나만 보낸다. 워커는 Tailscale로 `ticket_pair` 입력 한 건을 읽고 두 버전을 검증한다. 감성 분류와 임베딩을 별도 스레드에서 실행한 뒤 결과를 한 번에 회신한다. GPU 커널의 실제 병렬 실행 여부는 장치와 런타임에 따라 달라진다.
- 게이트웨이는 기존 호출자에게 해당 결과만 돌려준다. 한 모델의 추론이 실패하면 그 모델만 CPU로 전환한다. 공통 응답이 기한을 넘기면 두 호출 모두 CPU로 전환한다.
- 배포할 때는 워커 이미지와 예약 작업이 검사하는 PRIVATE_IMAGE 다이제스트를 함께 갱신하고 새 게이트웨이를 적용한다. 기존 ConfigMap이 이미지의 broker.py를 덮고 있다면 같은 버전으로 교체하거나 마운트를 해제한다. 구버전 워커의 준비 신호를 받으면 기존 분리 경로를 유지한다.
- 실제 검증 시 워커가 준비된 상태에서 같은 입력으로 두 API를 동시에 호출한다. 게이트웨이에 두 모델 모두 `paired True`와 `ok`가 남고, 다른 트래픽과 준비 확인을 제외한 RunPod 작업 수가 한 건 증가하는지 대조한다. 각 모델의 CPU 전환율과 총 응답 시간도 함께 측정한다.

## 로컬 검증

저장소 루트에서 Python 3.11 이상과 Docker를 사용한다. 모델 파일은 저장소 밖에 둔다. 빌더는 `weights.sha256` 허용 목록에 있는 파일만 복사하고 체크포인트의 SHA-256을 검사한다. 비공개 가중치가 담긴 이미지를 공개 저장소로 전송하지 않는다.

```sh
d=src/infra/runpod-inference
python3 -B -m unittest discover -s "$d"
python3 "$d/build.py" worker vip-runpod:local --sentiment "$SENTIMENT_DIR" --embedding "$EMBEDDING_DIR"
python3 "$d/build.py" control vip-control:local
bash src/infra/registry/build-classifier.sh serving "$(git rev-parse HEAD)" vip-serving:local
bash src/infra/registry/build-classifier.sh embedding "$(git rev-parse HEAD)" vip-embedding:local
```

## 배포 준비

- 기존 릴리스 절차로 CPU 서비스 두 곳에 새 클라이언트를 먼저 배포한다. 환경변수를 적용하기 전까지 CPU를 사용한다. 운영 자동 동기화가 켜진 경우 아래 패치와 동일한 환경변수를 배포 원본에도 반영한다.
- 검증한 워커와 제어 이미지를 비공개 레지스트리에 게시한다. 다이제스트로 고정한 경로를 각각 PRIVATE_IMAGE와 CONTROL_IMAGE에 지정한다. 워커 풀 AMPERE_24, GPU 1개, CUDA 12.8 이상을 사용한다. RTX 3090, L4, RTX A5000 중 한 기종을 배정받는다. 24GB MIG 장치는 제외한다. 워커도 기기 이름과 개수를 검사한다. dataCenterIds는 빈 배열로 두어 리전을 자동 선택한다. 특정 국가 안에서 처리해야 하는 데이터는 이 설정으로 보내지 않는다.
- Tailscale에서 게이트웨이에 `tag:vip-inference`, 워커에 `tag:vip-runpod-worker`를 부여한다. [정책 예시](tailscale-fragment.json)의 항목만 기존 tagOwners와 grants에 병합한다. 기존 정책 전체를 교체하지 않는다. 워커에서 게이트웨이 TCP 8443으로만 접근을 허용하고 다른 포괄적 허용 규칙을 점검한다. 재사용 가능한 임시 노드 키를 각각 발급한다. 워커에서 내부 DB 접근 권한은 필요 없다. VIP_GATEWAY에는 게이트웨이 MagicDNS 전체 이름을 넣는다. 메모리 상태를 사용하므로 게이트웨이 교체 후 이름 충돌과 DNS 변경을 점검한다.
- RunPod REST API v2로 Secrets에 `VIP_WORKER_TS`와 `VIP_CALLBACK`을 등록한다. `RUNPOD_SECRET_` 접두사는 워커 환경변수에서 참조할 때 붙인다. 각각 워커용 Tailscale 키와 게이트웨이와 공유할 난수 토큰이다. 내부 클라이언트 토큰은 별도로 생성한다. 각 토큰은 32바이트 이상의 독립된 난수를 16진수로 인코딩한다.
- 전용 엔드포인트를 생성할 때 RUNPOD_MANAGEMENT_KEY에 Serverless 목록 조회·생성 권한, RUNPOD_REGISTRY_AUTH_ID에 비공개 레지스트리 자격 증명 ID를 지정한다. 기존 엔드포인트 ID를 재사용하지 않는다. 생성 요청이 타임아웃되면 콘솔에서 먼저 중복 여부를 확인한다.

```sh
python3 "$d/create.py"
python3 "$d/create.py" --create
```

반환된 RUNPOD_ENDPOINT_ID를 전용 설정에 저장한다. 호출 키는 이 엔드포인트의 실행과 상태 조회로 제한하고, 예약용 관리 키는 조회·수정만 허용한다. 비밀값은 명령행 인수, Git, 로그에 남기지 않는다.

| 네임스페이스 | Secret | 키 |
| --- | --- | --- |
| voc-gpu | vip-registry | 제어 이미지용 dockerconfigjson |
| voc-gpu | vip-gpu | RUNPOD_ENDPOINT_ID, RUNPOD_INFERENCE_KEY, TS_GATEWAY_AUTHKEY, VIP_CLIENT_TOKEN, VIP_CALLBACK_TOKEN |
| voc-gpu | vip-schedule | RUNPOD_ENDPOINT_ID, RUNPOD_INFERENCE_KEY, RUNPOD_MANAGEMENT_KEY, PRIVATE_IMAGE |
| voc-live-ml, voc-embedding | vip-gpu-client | VIP_CLIENT_TOKEN |

### 인증 확인

- Tailscale에서 각 태그에 별도의 Reusable 및 Ephemeral 인증키를 발급한다. 기기 승인이 필요한 네트워크에서만 Pre-approved를 설정한다. 기존 전체 허용 규칙은 새 규칙을 추가해도 유지되므로 워커가 다른 장비로 접근할 수 없는지 확인한다.
- RunPod 추론 전용 키는 Serverless 호출 권한을 vip-sentiment-embedding 한 곳으로 제한한다. 상태 조회로 연결을 확인하고 기존 엔드포인트 및 관리 API 접근은 차단되는지 확인한다.
- 관리 키의 REST API v2 Secrets 쓰기는 최초 두 항목 등록 시 사용한다. 등록이 끝나면 권한을 회수한다. 게이트웨이 인증키와 내부 클라이언트 토큰은 RunPod에 전송하지 않는다.

## 단계 적용과 복구

전용 네임스페이스와 Secret을 준비한 뒤 클러스터 컨텍스트를 확인한다. 게이트웨이는 요청 상태를 메모리에 보관하므로 한 복제본만 사용한다. 외부 인그레스는 만들지 않는다.

```sh
python3 "$d/render.py" --control-image "$CONTROL_IMAGE" | kubectl apply --dry-run=server -f -
python3 "$d/render.py" --control-image "$CONTROL_IMAGE" | kubectl apply -f -
kubectl -n voc-gpu rollout status deployment/vip-gpu
```

게이트웨이 Tailscale 이름과 0/0 설정을 확인한 후 운영 시간에 아래 설정을 적용한다. 직후 예약 작업의 성공과 워커 한도를 확인한다. 클라이언트는 한 번에 하나씩 변경하고 실제 추론 경로를 검증한다.

```sh
python3 "$d/render.py" --control-image "$CONTROL_IMAGE" --enable | kubectl apply -f -
kubectl -n voc-gpu get jobs
ns=voc-live-ml
target=rollout/voc-live-classification-sentiment
kind=sentiment
patch="$(kubectl -n "$ns" get "$target" -o json | python3 "$d/render.py" --client "$kind" --enable)" &&
  kubectl -n "$ns" patch "$target" --type=json -p "$patch"
```

임베딩은 ns를 voc-embedding, target을 deployment/embedding-api, kind를 embedding으로 바꿔 동일하게 적용한다. 패치는 리소스 버전과 컨테이너 이름이 바뀌면 실패한다. 재조회한 뒤 변경 내역을 확인한다.

합성 요청으로 첫 호출 CPU 처리, 후속 GPU 처리, 두 모델의 동시 요청, 잘못된 응답과 네트워크 장애 시 CPU 전환을 확인한다. API 큐에 원문이 남지 않는지 확인하고 GPU와 CPU의 감성 레이블·임베딩 유사도를 비교한다. 현재 토크나이저 설정은 Intel과 동일하게 유지한다.

복구 시 두 클라이언트의 패치를 각각 --enable 없이 다시 생성해서 적용한다. 제어 리소스도 --enable 없이 적용하고 예약 작업이 최소·최대 0과 실제 워커 종료를 확인할 때까지 유지한다. 제어 API 장애 시 전용 엔드포인트의 워커 한도와 실행 상태를 콘솔에서 직접 확인한다. 기존 CPU 모델과 캐시는 유지한다.


## 운영 측정 방법

기존 티켓의 분석용 텍스트를 읽기 전용으로 조회하고 같은 모델 버전과 입력으로 두 서비스의 응답을 비교한다. 원문과 벡터는 로그에 남기지 않는다. 발송이나 작업 재등록 없이 측정하면 접수, 큐 대기, 카테고리, DB 적재 시간은 제외된다.

- 게이트웨이의 `route` 로그에서 모델별 `ok`와 서비스 응답을 대조한다. HTTP 200만으로 GPU 성공을 판단할 수 없다.
- `total_ms`는 게이트웨이가 작업을 보낸 뒤 결과를 기다린 시간이다. `fetch_ms`는 워커가 입력을 가져갈 때까지의 시간이다. 값이 -1이면 만료 전에 입력을 가져가지 못했다.
- `cold`는 준비 확인 대기, `busy`는 같은 모델 처리 중, `backoff`는 실패 직후 재시도 보류를 뜻한다. `timeout`과 `error`를 포함해 이 경우에는 CPU가 처리한다.
- 두 모델을 동시에 호출한 경우와 차례로 호출한 경우를 구분한다. 동시에 요청할 때는 둘 다 끝날 때까지의 시간을 직접 잰다. 각 모델의 중앙값을 더해 계산하지 않는다.

- `submit_ms`는 작업 제출 응답까지, `fetch_ms`는 워커가 입력을 요청하기까지 걸린 시간이다. 두 값은 시작점이 같고 순서가 바뀔 수 있어 합산하지 않는다. `infer_ms`는 워커에서 모델 함수를 호출한 경과 시간으로 전처리와 후처리도 포함한다. 두 모델을 함께 처리했다면 공유 작업 한 건의 값이다. 수집되지 않은 값은 -1로 표시한다.
- 게이트웨이를 먼저 갱신하고 워커 이미지를 교체한다. 이전 워커의 응답도 받을 수 있다. 워커의 사설 연결은 스레드별로 재사용하며 실패한 POST는 재전송하지 않는다. 변경 전후에는 준비 상태가 같은 요청끼리 비교하고 CPU 전환율도 확인한다.
- 준비 확인은 30초 후 다음 요청부터 재시도할 수 있다. 큐에서 30초 넘게 기다린 확인 응답도 마지막으로 발급한 일회용 식별자에 한해 큐 유효기간 300초 안에 받는다. 새 확인 요청을 발급하면 이전 식별자는 즉시 만료된다. 실제 입력이나 결과의 기한은 바뀌지 않는다.
- 게이트웨이의 `worker_ready_ms`는 마지막 준비 요청부터 응답까지다. 워커의 `models_loaded_ms`와 `tailnet_ready_ms`는 각각 모델 초기화와 사설망 연결 시간이다. 워커 프로세스가 뜨기 전 이미지 다운로드와 장비 할당은 두 값에 포함되지 않는다.
