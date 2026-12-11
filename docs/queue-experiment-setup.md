# Kafka·PostgreSQL 대기열 비교 실험

저장소 루트에서 PowerShell과 Docker Desktop Linux 엔진, Compose 2.24.4 이상을 사용한다. 실험 프로젝트 이름은 `voc-queue-experiment`다. 회사의 일반 플랫폼과 별도 포트·볼륨을 사용하고 Discord·Gmail 실채널 수집기를 실행하지 않는다.

## 시작

```powershell
$local = '.local/queue-experiment'
New-Item -ItemType Directory -Force $local | Out-Null
foreach ($name in 'postgres-password','django-secret-key') {
    if (-not (Test-Path "$local/$name")) {
        [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)) |
            Set-Content "$local/$name" -Encoding ascii -NoNewline
    }
}
'DISCORD_CHANNEL_ID=1' | Set-Content "$local/compose.env" -Encoding ascii
$compose = @('compose', '--env-file', "$local/compose.env", '-f', 'compose.experiment.yaml')
docker @compose --profile ui --profile kafka --profile postgres build ticket-desk experiment-runner queue-jobmanager
docker @compose --profile ui --profile kafka --profile postgres up -d --no-build --wait
```

- 플랫폼 [데이터 리니지 → 검증](http://127.0.0.1:18182/lineage/?view=validation). 실험 DB는 별도 계정을 사용한다. [README의 계정 등록 절차](../README.md)를 실험 Compose에 적용해 엔지니어 또는 슈퍼 관리자 권한으로 로그인한다.
- Flink 대시보드는 [Kafka](http://127.0.0.1:18181)와 [PostgreSQL](http://127.0.0.1:18184)에 각각 있다. 실행 전에 로그에서 두 잡이 `RUNNING`인지 확인한다.
- 종료하려면 `docker @compose --profile ui --profile kafka --profile postgres down`을 실행한다. 이 명령은 볼륨과 실행 이력을 보존한다.

## 처리 경로

- Kafka는 원래의 SQLite 발행기, Kafka 원문·요청·결과 토픽, Flink `StandardizeJob`과 DB 워커를 사용한다. DB는 `voc`, SQLite는 `sqlite_spool`이다.
- PostgreSQL 모드는 전용 SQLite 볼륨 `queue_spool`에서 DB `voc_queue`로 직접 적재한다. 기존 Bronze 저장 함수가 Bronze와 `voc.standardize_outbox`를 한 트랜잭션에서 등록한다. Flink가 JDBC로 `FOR UPDATE SKIP LOCKED` 선점 후 기존 `NormalizeMessage`를 실행한다. 정제 결과는 같은 대기열에 반환되며 기존 Silver 저장 함수 또는 검토 기록 쓰기와 작업 완료 처리를 한 DB 트랜잭션에서 확정한다. 정제 선점은 5초 뒤 만료되고 최대 3회 시도한다. 결과 저장 실패도 별도로 재시도한다.
- 두 경로는 단일 Flink 병렬도, 동일한 합성 일반 Discord 메시지와 Gmail 문의, 실행별 원천 식별자를 사용한다. Discord 답글·실채널 동작은 이 실험 입력에 포함되지 않는다. 실행 ID로 입력과 저장 결과를 대조한다.
- 첫 SQLite 등록 시각부터 마지막 Silver 저장 마커까지 측정한다. 마커는 결과 저장과 동일한 DB 트랜잭션에 기록되며 커밋된 행만 집계한다. 모드별 유휴 폴링과 메시지 전달, DB 작업 선점, 결과 저장 차이가 함께 포함된다. 예를 들어 기존 Kafka 발행기의 유휴 대기는 500ms이고 PostgreSQL 실험 폴링은 40ms다.

## 브로커 없이 확인

실험에 다른 실행이 없을 때 Kafka 쪽 컨테이너만 멈춘다.

```powershell
docker @compose --profile kafka stop publish db-worker jobmanager taskmanager kafka
docker @compose --profile ui --profile postgres up -d --no-build --wait
```

검증의 성능 비교에서 **Kafka 비사용 · PostgreSQL 대기열**로 실행한다. 두 모드로 돌아가려면 시작 명령의 `up`을 다시 실행한다.

## 반복 측정과 시연

화면에서 **경로 선택 → 100건 → 실행 → Silver 진행률 확인 → 다른 경로로 100건 실행 → 완료 결과 비교** 순으로 시연할 수 있다. 1,000건, 5,000건, 40,000건, 100,000건, 300,000건도 같은 화면에서 선택할 수 있다. 5,000건 이상은 SQLite에 500건 단위로 등록한다. 등록이 끝나기 전에는 SQLite 등록 건수와 Silver 건수를 함께 표시한다. 지표 표의 입력 건수 선택으로 표시할 완료 결과를 바꾼다. 대용량 실행 제한은 5,000건 약 21분, 40,000건 약 2시간 47분, 100,000건 약 6시간 57분, 300,000건 20시간 50분이며 서비스 기동 시간은 포함하지 않는다.

```powershell
Get-Content -Raw tools/measure-queue-experiment.py |
    docker @compose --profile kafka --profile postgres exec -T experiment-runner python - --repeats 3 |
    Set-Content -LiteralPath "$local/benchmark.json" -Encoding utf8
```

파일에는 개별 실행 ID와 지표, 건수별 모드 중앙값이 담긴다. 빠른 검증은 `--repeats 1 --sizes 100`으로 실행한다. 화면과 CLI 실행은 같은 저장 기록을 사용하고, 활성 실험은 한 번에 하나만 허용한다. 대용량 CLI 실행에는 --sizes 5000 40000 100000 300000과 원하는 --repeats 값을 명시한다.


## 채널 이벤트 검증과 부하 검증

- **채널 이벤트 검증** 탭은 Gmail·Discord 형식의 합성 입력을 기존 어댑터 함수에 전달한다. Gmail 검증의 HTTP 응답을 로컬에서 대체하며, Kafka 원문 컬럼은 실제 브로커의 토픽·파티션·오프셋을 직접 읽는다. 같은 원본 ID 재수신을 선택하면 같은 이벤트의 SQLite 등록 건수와 수집 중복 차단 결과를 확인할 수 있다. 실채널 연동 여부는 별도 테스트가 필요하다.
- **600건/초 산정·부하 검증** 탭에서 가정과 실측 구분 및 산식 결과를 브라우저에 보관한다. 확인되지 않은 업무 가정은 공란으로 시작한다. 10·100·600건/초와 5·30·60·300초의 조합을 선택할 수 있다.
- 부하 지표는 SQLite에 실제로 등록된 시각, Kafka 원문 수신을 DB에 남긴 시각, 별도 실험 회사의 티켓 INSERT 트랜잭션에서 남긴 저장 시각으로 계산한다. 표의 입력 시간 동안 평균은 설정한 입력 구간에 발생한 건수만 입력 시간으로 나눈 값이다. 그래프와 누적 건수에는 이후 저장 구간도 포함한다. 높은 목표값을 설정하는 것과 처리가 그 속도에 도달하는 것은 별도로 확인한다.
- 기존 경로 비교와 새 부하 실험은 같은 실험 환경에서 동시에 시작할 수 없다. 두 탭 모두 기존 회사별 데이터 리니지 화면과 독립되어 있다.


## 경로별 단계 지표

Kafka 사용·미사용 성능 비교에서 완료 결과의 입력 건수를 고르고 **단계별 지표 불러오기**를 누른다. 전체 평균 Silver 처리량은 실행에 저장된 전체 이벤트 수를 전체 소요 시간으로 나눈 값이다. 단계 표는 실제 저장 시각이 있는 표본에 한해 이벤트당 평균·P95 지연과 단계 전체의 처리량을 표시한다. 구간 처리량의 시간 범위는 첫 표본 시작부터 마지막 표본 완료까지다. 표시하는 합계 구간은 개별 구간과 겹친다.

- Kafka는 SQLite 발행 확인, Kafka 레코드 시각, 소비 시작, Bronze·Silver 기록 시각을 사용한다. 요청과 결과 레코드 시각 사이에는 Flink 실행과 메시지 대기·전달이 함께 포함된다.
- PostgreSQL 대기열은 직접 적재 시작, Bronze·대기열 기록, Flink 선점과 결과 등록, Silver 적재 시작과 완료를 사용한다.
- 상세 시각 기록을 추가하기 전에 완료한 실행도 기존 기록이 남아 있는 구간을 조회할 수 있다. 세부 시각이 없거나 순서가 맞지 않는 이벤트는 해당 구간의 표본에서 제외한다.
