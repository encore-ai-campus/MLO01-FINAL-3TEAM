# Agent Worker 배포 절차 (#414)

Runtime GitOps는 develop 대상 PR에서 이미지를 검사하고 develop 반영 후 승인된 게시 경로에서 이미지와 GitOps 스냅샷을 만든다. 세 서비스는 같은 vip-runtime-agent digest를 쓴다. 최초 Deployment와 Argo CD 연결은 배포 담당자가 따로 준비한다. 스키마 설치만으로는 신규 접수를 켜지 않는다. 이미 활성화된 DB에서는 배포 전에 상태를 확인한다.

## DB와 Secret 준비

voc-live에 아래 이름으로 준비한다. 이름은 이번 매니페스트의 기본값이다. 클러스터에 맞춰 이름을 바꿀 때는 agent_bootstrap.py와 테스트를 함께 수정한다. 실제 값은 Git, 이슈, 로그에 남기지 않는다.

| Deployment | DATABASE_URL 키를 가진 Secret | PostgreSQL 그룹 역할 | 추가 Secret |
| --- | --- | --- | --- |
| agent | agent-db | voc_agent_worker | agent-gpu, agent-policy, 필요 시 agent-gpu-ca |
| agent-delivery | agent-delivery-db | voc_agent_delivery | agent-discord |
| agent-watch | agent-watch-db | voc_agent_watch | 없음 |

### 기존 플랫폼 DB에 Agent를 처음 도입할 때

**기존 티켓과 재문의 처리 로직까지 함께 갱신한다.** Agent 전용 SQL 3개만 실행하면 기존 티켓에 필요한 컬럼과 재문의 판정 조건이 누락된다.

1. 배포 담당자는 대상 DB와 배포할 커밋을 확인하고, 자동 배포에서 아래 스키마 적용을 담당하는지 확인한다. 자동·수동 작업을 중복 실행하지 않는다.
2. [기존 PostgreSQL 업그레이드 절차](../../collector/README.md#기존-postgresql-업그레이드)에 따라 DB를 사용하는 서비스를 중지하고 백업한다. DBA는 위 표의 NOLOGIN 그룹 3개를 스키마 적용 전에 만든다.
3. 플랫폼 DB 소유자 권한으로 배포 커밋의 [schema-order.txt](../../collector/schema-order.txt)에 있는 **모든 SQL을 목록 순서대로 한 트랜잭션에서** 적용한다. 목록 앞부분의 `ticket_schema.sql`이 기존 티켓에 Agent 상태·메시지 버전·질문 횟수·기한·종료 시각을 추가한다. 이어서 `ticket_recontact_schema.sql`이 Agent 처리 중인 티켓을 재문의 후보에서 제외한다. 목록 마지막에 `agent_schema.sql`, `agent_intake.sql`, `agent_worker.sql`이 실행된다.
4. 트랜잭션 성공을 확인하고 아래 읽기 전용 SQL로 점검한다. 첫 쿼리는 컬럼 오류 없이 실행되고 두 번째 쿼리는 두 값이 모두 true여야 한다. 실패하면 Worker 배포와 신규 접수 활성화를 보류한다.

```sql
SELECT agent_state, customer_message_revision, agent_question_count,
       agent_deadline_at, agent_closed_at
FROM public.ticket LIMIT 0;

SELECT pg_get_functiondef('voc.mark_inquiry_intake()'::regprocedure) LIKE '%peer.agent_state%' AS intake_updated,
       pg_get_functiondef('voc.inquiry_candidates(uuid)'::regprocedure) LIKE '%peer.agent_state%' AS candidates_updated;
```

모니터링 조회용 `src/monitoring/schema.sql`은 별도 모니터링 배포 절차로 적용한다. 최초 도입 시 신규 문의 접수는 아래의 별도 승인 단계까지 비활성 상태로 둔다.

### 계정 및 서비스 설정

그룹이 없을 때 건너뛴 권한은 그룹 생성 후 재적용한다. 각 전용 LOGIN에 CONNECT와 해당 그룹 하나만 INHERIT로 부여한다. 추론 계정은 SET ROLE voc_agent_worker도 가능해야 한다. 각 URL에는 같은 플랫폼 DB의 서비스 호스트, 포트, DB명, 전용 사용자와 인증 정보, 클러스터 TLS 옵션을 넣는다. 특수 문자는 URI 인코딩한다.

- agent-gpu에 VOC_AWS_GPU_HOST(호스트명만), VOC_AWS_GPU_API_KEY, 복수 모델 선택용 VOC_AWS_GPU_MODEL과 선택적인 VOC_AWS_GPU_CA_FILE을 설정한다. 별도 CA는 agent-gpu-ca를 /config/gpu에 마운트한다. 웹과 동일한 Tailscale DNS, TLS 및 인증으로 GET /v1/models, /v1/chat/completions 도구 호출과 JSON Schema, /tokenize, /health 지원을 확인한다.
- 단일 모델 교체 시 Agent 배포 설정을 바꿀 필요가 없다. 복수 모델을 제공하면 Worker 환경변수 VOC_AWS_GPU_MODEL에 사용할 ID가 연결됐는지 확인한다. 새 모델에 맞는 도구 호출 파서와 JSON Schema 지원은 GPU 서버에서 별도로 확인한다.
- agent-policy에 웹의 VOC_EMBEDDING_POLICY_QUERY_URL, VOC_EMBEDDING_INDEX_URL, VOC_EMBEDDING_QUERY_REVISION과 필요한 경우 VOC_EMBEDDING_API_TOKEN을 넣는다. 스케줄 가능한 노드의 /config/embedding/tokenizer.json이 해당 버전과 일치하고 UID 65532가 읽을 수 있어야 한다. hostPath 금지 환경은 최초 적용 전에 같은 위치에 읽기 전용 PVC 등을 연결한다.
- agent-discord에 VOC_AGENT_BOT_ID, VOC_DISCORD_REPLY_SOURCE_COMPANY, VOC_DISCORD_REPLY_PARENT_ID, discord_token을 넣는다. 토큰은 발송 Pod의 /run/secrets/discord_token에만 마운트한다. 상위 채널은 검증용이다. 발송 대상은 원본 문의에서 찾은 비공개 스레드다. 서버·회사·채널 매핑, 봇의 스레드 접근 및 발송 권한을 확인한다. 노출된 토큰은 교체한다.

## 최초 연결과 점검

승인된 GitOps 체크아웃 경로를 SNAPSHOT으로 지정한다. vip-web-registry 이미지 풀 권한, 네트워크와 위 Secret 준비를 마친 뒤 저장소 루트에서 실행한다.

```bash
python3 src/infra/registry/agent_bootstrap.py "$SNAPSHOT" > workers.json
kubectl apply --dry-run=server -f workers.json
kubectl apply -f workers.json
for key in agent agent-delivery agent-watch; do
  kubectl -n voc-live rollout status deployment/"$key" --timeout=5m
  python3 src/infra/registry/runtime_delivery.py "$key" > "$key-app.json"
  kubectl apply -f "$key-app.json"
done
```

Argo CD에서 세 앱의 Synced/Healthy 및 실제 imageID를 확인한다. 이후 자동 동기화 대상은 이미지다. Secret 환경 변수 교체 시 해당 Pod를 재시작한다. 각 프로브는 마지막 DB 처리 루프가 360초 이내인지 검사한다. 외부 서비스 상태는 별도 검증한다. 격리 환경에서 승인된 테스트 문의로 고객용 문서 검색, 스레드별 답변 및 이관 안내를 확인한다.

## 별도 승인 후 신규 접수 전환

DBA가 세 Pod 준비, 외부 연결, 최근 30초 내 voc.agent_worker.heartbeat_at 갱신 및 미해결 장애 유무를 점검한다. 활성화 전 수신한 티켓은 기존 경로를 유지한다. 아래 SQL은 자동 배포에 포함하지 않는다.

```sql
INSERT INTO voc.agent_watch AS w (service, enabled_at, last_checked_at, intake_enabled)
SELECT 'discord-agent', now(), now(), true
WHERE EXISTS (SELECT FROM voc.agent_worker WHERE heartbeat_at > now() - interval '30 seconds')
ON CONFLICT (service) DO UPDATE SET intake_enabled = true, enabled_at = now()
WHERE NOT w.intake_enabled
RETURNING enabled_at;
```

반환이 없으면 이미 활성 상태인지, 추론 Worker가 정상인지 확인한다. last_checked_at의 지속 갱신, 신규 접수와 이관, 발송 대기 수를 확인한다. Watch는 5분 장애 시 확정한 이관을 복구 후에도 처리하며 72시간 만료를 관리한다.

## 중지 및 롤백

```sql
UPDATE voc.agent_watch SET intake_enabled = false WHERE service = 'discord-agent';
```

이 조치는 신규 접수만 중지한다. 기존 처리와 만료 감시를 계속하려면 행을 삭제하지 않는다. 잘못된 발송 우려가 있으면 발송 앱 자동 동기화를 중지하고 agent-delivery를 먼저 0개로 축소한다. 결과가 불명확한 메시지는 발송 증거 대조 전 재전송하지 않는다. 세 앱 동기화를 일시 중지하고 이전 GitOps 스냅샷의 공통 digest를 함께 복원한 뒤 재동기화한다. 최초 설치라 이전 이미지가 없으면 대기 중인 문의를 이관하고 voc.agent_outbox, voc.agent_handoff_notice와 진행 중인 만료 대상을 확인한 후 중지한다. DB 기록을 삭제하지 않는다. 재활성화는 별도 승인 후 진행한다.

격리 검증은 저장소 루트에서 AGENT_TEST_IMAGE에 로컬 이미지 태그를 지정하고 AGENT_COMPOSE_TEST=1 bash src/collector/test_agent_schema.sh로 실행한다. PR에서는 AGENT_IMAGE_ONLY=1로 세 역할과 스레드 분리, 만료 및 이관을 검사한다.
