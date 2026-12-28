# VM별 CPU 대기 시간 확인

Mac 관측기의 기존 SSH 세션으로 K3s 서버 VM 3대와 DB VM 3대에서 15초마다 읽는다. VM에 패키지를 설치하거나 커널 설정을 바꾸지 않는다. Windows 호스트 3대는 기존 수집 항목을 유지한다.

## 수집기 갱신

기존 Mac 관측기와 `observe.ssh`, `samples/fleet.prom`을 읽는 Prometheus의 `fleet` 작업이 필요하다. 저장소에는 공개 가능한 Linux 지표 처리 로직과 기존 수집기에 적용할 설치 도구만 둔다. 호스트 목록과 SSH 설정은 운영자의 Mac에 남는다.

저장소 루트에서 다음을 실행한다. 첫 설치 명령은 기존 스크립트와 Linux로 보낼 코드의 문법을 검사한다. `--apply`는 기존 파일을 같은 디렉터리의 `collector.py.before-wait-<UTC>`로 백업한 뒤 파일을 원자적으로 교체한다. 이미 설치됐거나 원본 코드 구조가 다르면 덮어쓰지 않는다.

```sh
set -eu
sampler="$HOME/.local/share/vip-v44/mac-observe/collector.py"
(cd src/monitoring && python3 -B -m unittest test_fleet_cpu)
python3 -B src/monitoring/install_fleet_cpu.py "$sampler"
python3 -B src/monitoring/install_fleet_cpu.py "$sampler" --apply
launchctl kickstart -k "gui/$(id -u)/local.vip.infra-sampler-v44"
```

재적재는 Mac 수집 프로세스에만 적용한다. 처음 한 표본은 누적값만 제공하고, 두 번째부터 구간별 대기를 계산한다. 복구 시 설치 도구가 출력한 백업 파일명을 확인하고 백업 이후 추가 변경이 없는지 검토한 뒤 해당 파일을 원래 경로에 복원한다. 위의 `launchctl` 명령으로 수집기를 다시 시작한다.

## 해석과 단위

기존 `node`(VM), `host`(물리 장비), `kind`(`server`, `db`) 라벨을 유지한다. 아래 지표명에는 모두 `vip_` 접두사가 붙는다.

| 지표 | 정의 |
|---|---|
| `cpu_pressure_some_avg10_percent` | Linux `/proc/pressure/cpu`의 some avg10. 실행 가능한 작업 중 하나 이상이 CPU를 기다린 시간 비중의 10초 이동평균(%) |
| `cpu_pressure_some_seconds_total` | some total(µs)을 1,000,000으로 나눈 누적 벽시계 시간(초) |
| `schedstat_wait_seconds_total` | `/proc/schedstat` CPU 행에서 CPU 이름을 제외한 8번째 값(ns)을 vCPU 전체에 걸쳐 합산하고 초로 변환 |
| `schedstat_timeslices_total` | 같은 행의 9번째 값인 실행 구간 수의 누적 합 |
| `schedstat_wait_seconds_per_second` | 두 표본 사이 누적 대기 초 증가량을 실제 경과 초로 나눈 값. 병렬 대기가 합산되므로 1을 넘을 수 있다 |
| `schedstat_wait_per_slice_milliseconds` | 누적 대기 초 증가량 × 1,000 ÷ 실행 구간 수 증가량. 티켓당 지연이나 HTTP 처리 시간이 아니다 |
| `cpu_pressure_available`, `schedstat_available` | 각 소스의 읽기와 파싱 성공은 1, 실패는 0이다. 누락된 관측을 대기 0으로 채우지 않는다 |

커널의 schedstat 버전 15~17 CPU 행을 처리한다. 실행 구간 수 증가가 없으면 평균을 내지 않는다. 카운터 초기화, CPU 구성 변경, 샘플 누락 또는 45초 이상 간격에서는 구간별 대기값을 생략한다. 장비 수집 자체가 45초 이상 멈추면 기존 수집기가 해당 VM 지표를 내보내지 않으므로 가용성과 시계열 개수를 함께 본다.

## Prometheus 검증

Mac Prometheus에서 조회한다. 두 가용성 지표의 정상 장비 수는 각각 6, 기존 CPU 지표 수는 9다.

```promql
count(vip_cpu_pressure_available{job="fleet"} == 1)
count(vip_schedstat_available{job="fleet"} == 1)
count(vip_cpu{job="fleet"})
```

장기 비교에는 같은 시간 범위의 카운터 차이를 사용한다. 아래 수식은 순서대로 2분 PSI 비중(%), VM별 초당 누적 대기(초/초), 실행 구간당 가중 평균 대기(ms)를 구한다. 표본 간격에 따라 단일 수집 시점의 게이지와 차이가 날 수 있다.

```promql
100 * rate(vip_cpu_pressure_some_seconds_total{job="fleet"}[2m])

rate(vip_schedstat_wait_seconds_total{job="fleet"}[2m])

1000 * rate(vip_schedstat_wait_seconds_total{job="fleet"}[2m])
  / (rate(vip_schedstat_timeslices_total{job="fleet"}[2m]) > 0)
```

급증 구간은 `max_over_time(vip_schedstat_wait_seconds_per_second{job="fleet"}[2m])`와 임베딩 CPU 사용량, 같은 시간대의 웹 P95를 대조한다. 배포 전 수집하지 않았던 대기 시간은 과거 CPU 사용률에서 환산할 수 없다.
