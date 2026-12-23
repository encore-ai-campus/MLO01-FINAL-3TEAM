# V.I.P 온프레미스 모니터링 및 복구

기존 Mac Grafana, Prometheus, Windows VirtualBox 운영 환경에 적용하는 변경이다. SSH 키, 호스트 주소, 계정 정보, 대시보드 캡처는 저장소 밖에 둔다.

## 대시보드와 경보

1. 운영 규칙과 대시보드, 테마, SSH 설정을 백업한다. 기존 JSON 형식의 Prometheus 규칙을 `python3 add_rules.py rules.yml > candidate.json`으로 변환하고 `promtool check rules candidate.json`으로 검사한다. 운영 파일과 출력 경로를 구분한다.
2. Mac 수집기 폴더에서 `queue_metrics.py`를 장기 실행한다. 기존 SSH 별칭 두 개를 순서대로 사용해 현재 주 서버에서 읽기 전용 집계를 수행한다. 운영 점검 계정의 기존 Kubernetes 실행 권한이 필요하다. 원문, 식별자, 오류 본문은 내보내지 않는다. 수집 실패 시 이전 표본의 시각을 유지한다.
3. 내부 샘플 서버에서 `/queue.prom` 경로만 추가 허용한다. Prometheus가 이 경로를 `vip-queues` 작업으로 수집하도록 설정한다. 기존 클러스터 수집기의 서비스 목록에 Gmail, Discord, Silver 저장 워커, 분류 워커를 추가한다. 신규 지표를 확인하고 규칙을 반영한다.
4. 파일 프로비저닝 폴더의 복사본에 `python3 boards.py <폴더>`를 실행한다. 인프라 경보 수와 이력을 해당 대시보드에 한정하고, 네트워크 패널에 공통 표본 시각을 추가한다. Grafana 템플릿의 기존 경보 스크립트 본문을 `vip-alarms.js`로 교체한다. 기존 nonce와 인증을 유지한다. Grafana 재시작 후 전용 창을 새로 고친다.
5. 세 화면은 경보의 `dashboard` 레이블로 대상을 결정한다. 키오스크의 카드와 접힌 알림은 1.5배다. Mac 시스템 알림은 모든 영역을 받는다. 시간대와 조회 기간, 표본 시각을 맞춰 비교한다. 공개 HTTPS, 내부 경로, VPN, CloudWatch의 주기는 각각 다르다.
6. 복구 시 규칙·스크레이프 설정과 테마 파일을 백업본으로 함께 되돌리고 설정 검증 후 다시 로드한다. 대시보드에 연결된 경보 레이블과 팝업 버전이 다르면 경보가 누락될 수 있다.

| 영역 | 추가 경보 기준 |
|---|---|
| 인프라 | Windows CPU 75% 이상 90% 미만 5분, 90% 이상 2분 |
| 티켓 | 최근 15분 표준화·분류 실패 1건 이상 15초, 대기 20건 이상 또는 가장 오래된 대기 120초 초과 1분 |
| 수집 | 큐 표본 150초 초과·누락 1분, 네트워크 표본 80초 초과·누락 1분 |
| DB | WAL 스트림과 PostgreSQL 오퍼레이터의 준비된 Pod가 45초간 없음 |
| 네트워크 | 공개 경로 실패 1분, ALB 5xx 1건 이상 30초, 정상 대상 0대 30초 또는 1대 2분 |
| 지연 | 릴레이 경유 2분, VPN 연결·측정 실패 1분, RTT 100ms 초과 2분, 10분 로그인 P95 1.5초 초과 3분 |
| CloudWatch | 조회 실패 또는 갱신 330초 초과가 2분간 지속 |

임베딩은 발행 전 대기까지만 감시한다. 분석 완료 시간은 이 지표로 계산할 수 없다. ALB 정상 대상 수는 수집 구간의 최솟값이므로 복구 후에도 한동안 낮게 표시될 수 있다.

## Windows 자동 기동과 점검 순서

- VM을 등록한 계정의 전용 폴더 `%LOCALAPPDATA%\VIP-Grafana`에 `vm-start.cjs`를 두고, 같은 계정에서 `register-vms.ps1 -Suffix 01`을 실행한다. 호스트별로 01, 02, 03 중 해당 번호를 선택한다. Node.js와 VirtualBox 설치 경로를 먼저 확인한다.
- 작업 스케줄러의 `VIP VirtualBox Pair`는 부팅 30초 후와 로그인 시 실행한다. S4U 방식으로 로컬 프로필을 사용한다. 실행 중이거나 일시 정지된 VM은 조작하지 않는다. 로그는 전용 폴더의 `vm-start.json`에 남는다. 화면은 별도 대화형 로그인 작업이 담당한다. 기존 전용 실행기를 쓰는 경우에만 `upgrade-display.ps1`을 한 번 실행한다. 원본 해시가 다르면 중단한다. 변경 후 로그인 시 Chrome을 열지 못하면 15초 간격으로 최대 10번 시도한다.
- SSH 설정 파일과 같은 디렉터리에 실행 권한을 준 `jump.sh`를 배치하고 내부 대상에만 `ProxyCommand /절대경로/jump.sh %h %p`를 지정한다. 두 경유지 자체는 직접 연결하며 호스트 지문 검증을 유지한다. 기존 터널은 끊어진 뒤 재접속할 때 새 경로를 선택한다.
- 점검 전 백업, etcd 과반, Patroni의 주 서버 한 대·동기 복제본·복제 지연, 단일 Pod 중단 영향을 확인한다. PDB를 낮추거나 강제 전원 종료를 사용하지 않는다. 주 서버의 물리 호스트는 먼저 동기 복제본으로 계획 승격하고 쓰기 경로를 확인한다.
- 한 호스트씩 게스트 OS 정상 종료를 요청한다. 두 VM 모두 전원이 꺼진 경우에만 Windows를 재부팅한다. 기동 후 VM 두 대, Kubernetes 노드 6대, DB 복제, WAL 백업, 응용 서비스, SSH 터널 및 로그인 화면이 돌아온 뒤 다음 호스트로 진행한다. 실패 시 다음 호스트를 중단하고 해당 호스트부터 복구한다.

### 순차 재부팅 확인 절차

1. 각 제어 노드에서 `sudo k3s kubectl get --raw=/readyz`가 `ok`인지 확인한다. `patronictl list`로 주 서버와 동기 복제본, 복제 지연을 확인한다. 리더 임대 갱신 실패나 etcd 처리 지연이 반복되면 점검을 미룬다.
2. 주 서버를 옮길 때는 계획 전환을 사용하고, 새 주 서버로 웹의 읽기·쓰기 연결이 열리는지 확인한다. 기존 주 서버가 복제본으로 돌아왔는지 확인한다.
3. 해당 Windows에서 `VBoxManage list runningvms`로 대상 VM을 확인하고 각 VM에 `VBoxManage controlvm <VM명> acpipowerbutton`을 한 번씩 실행한다. `VBoxManage showvminfo <VM명> --machinereadable`에서 두 VM 모두 `VMState="poweroff"`인지 확인한다. 응답이 없거나 다른 VM이 실행 중이면 호스트 재부팅을 보류한다.
4. 재부팅 후 작업 스케줄러의 성공 기록과 게스트 기동 시각을 대조한다. 제어 노드 API, DB 역할과 WAL 스트림, 필수 서비스, 실제 Flink 작업과 공개 경로가 안정된 뒤 다음 호스트로 넘어간다. `patronictl history`와 Patroni 로그에서 같은 주 서버가 재승격된 경우도 확인한다.

## 검증

```sh
python3 -m unittest discover -s infra/onprem
node infra/onprem/test-vms.cjs
node --check infra/onprem/vip-alarms.js
# Playwright와 Chromium이 설치된 환경에서 실행한다.
node infra/onprem/test-popup.cjs
python3 infra/onprem/rule_cases.py | promtool test rules /dev/stdin
```

마지막 명령은 운영과 동일한 규칙 파일이 `/etc/prometheus/rules.yml`에 있는 테스트 환경에서 실행한다.
