# GPU 운영 시간과 CPU 대체 시간 비교

기존 Mac 관측기의 Prometheus와 운영 DB를 읽어 최근 7일의 성능을 집계한다. 추가 로그인 요청이나 추론 작업은 생성하지 않는다. Mac Docker Compose 프로젝트의 prometheus 서비스와 운영자가 관리하는 vip-admin의 읽기 권한이 필요하다. DB 명령은 읽기 전용 트랜잭션과 8초 제한을 사용한다.

## 실행

CUTOVER에는 두 웹 Pod의 교체가 끝난 시각을 UTC 오프셋과 함께 지정한다. 배포 직후 측정과 대조할 때는 같은 기준 시각을 유지한다. OBSERVE는 기존 Mac 관측기의 Compose 디렉터리다.

```sh
python3 -B -m unittest discover -s infra/onprem
python3 -I -B infra/onprem/inference_windows.py \
  --compose-dir "$OBSERVE" --admin "$HOME/.local/bin/vip-admin" \
  --cutover "$CUTOVER" --output "$OBSERVE/LIVE-WINDOWS.md"
```

- Mac 관측기의 사용자 LaunchAgent는 검증한 스크립트의 별도 사본을 1,800초마다 실행한다. 작업 브랜치를 정리해도 실행 파일은 유지된다. 운영본을 갱신할 때는 기존 사본을 백업하고 위 명령으로 확인한 스크립트를 교체한다. 환경 변수에는 Docker CLI 디렉터리를 포함한다.
- 작업 상태는 `launchctl print "gui/$(id -u)/local.vip.inference-windows-v44"`로 확인한다. 중단은 `launchctl bootout "gui/$(id -u)/local.vip.inference-windows-v44"`로 한다. 재로그인 후에도 중단하려면 사용자 LaunchAgents 폴더 밖으로 해당 plist를 옮긴다.
- 측정 시각이 180초 넘게 지난 로그인 표본이나 DB·Prometheus 조회 실패 시 직전 보고서를 유지한다. 갱신 시각과 종료 코드를 확인한다. Mac 절전이나 네트워크 중단으로 생긴 수집 공백을 0으로 대체하지 않는다.

## 해석

- 한국 시간 2026-12-28부터 매일 09시부터 18시 직전까지(이전 기록은 평일 13~18시)를 GPU 예약 구간으로 둔다. 실제 요청은 서버 준비와 장애 상태에 따라 달라지므로 세 모델의 경로가 확인된 티켓만 AWS, Intel, 혼합으로 구분한다. 모델 API별 최근 7일 중 Pod당 마지막 10,000개 로그 행을 메모리에서만 대조한다. 로그 순환이나 Pod 교체로 근거가 사라지면 미확인으로 바뀔 수 있다. ID와 로그 원문은 보고서에 보존하지 않는다.
- 티켓은 최초 분석 버전의 감성·카테고리 적용 및 임베딩 발행이 모두 끝난 시점까지 측정한다. 수정·재시도 시점의 벡터 내용을 재구성하지 않는다. 수동 분류 등 두 작업만 요청하는 티켓은 완료율의 분모에만 포함될 수 있다.
- 로그인 측정은 기존 30초 간격의 외부 프로브다. 애플리케이션 전체의 사용자 P95와 구분한다. 5분 단위 VM 통계에는 [CPU 대기 지표](../../src/monitoring/FLEET_CPU.md)가 필요하다. 사용률이 낮아도 같은 순간에 여러 작업이 실행되면 대기 시간이 늘어날 수 있다.
