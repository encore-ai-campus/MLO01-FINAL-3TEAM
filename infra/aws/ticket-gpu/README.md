# 감성·임베딩 전용 GPU

서울 리전에 g4dn.xlarge 1대와 암호화한 100 GiB gp3 루트 볼륨을 둔다. 기존 Gemma GPU와 별도 S3 키 `ticket-gpu/terraform.tfstate`를 사용한다. 프로젝트의 기존 GPU 스택이나 그 상태 파일에 덮어쓰지 않는다.

## 준비와 검증

1. 승인된 계정, 서울 리전 Ubuntu 24.04 GPU AMI, 인터넷 송신이 가능한 서브넷, 수신 규칙이 없는 보안 그룹과 SSM 인스턴스 프로필을 확인한다. 실제 값과 백엔드 버킷은 저장소 밖에 보관한다. 예제 값은 테스트 전용이다.
2. 이 디렉터리에서 `terraform init -backend-config="bucket=$STATE_BUCKET" -backend-config=key=ticket-gpu/terraform.tfstate`를 실행한다. 최초에는 `onprem_gpu_verified=false`로 plan을 검토한다. 시작은 꺼 두고 정지 예약은 항상 켜 둔다. 최초 생성 즉시 EC2 비용이 발생하므로 운영 시간 중 진행한다.
3. SSM으로 설치한 Tailscale의 장비 이름은 `vip-gpu-02`다. `vip-k3s-02`에서 이 장비의 TCP 443만 허용한다. 개별 Tailscale IPv4 주소를 사용하며 EC2 공인 IP로 서비스를 열지 않는다. 장비 재등록으로 사설 IP가 바뀌면 접근 정책, 인증서와 클라이언트 설정을 함께 교체한다.
4. GPU 호스트에서 root로 `bash runtime/install.sh`를 실행한다. 모델 배포와 클라이언트 검증은 [운영 절차](../../../src/infra/aws-inference/README.md)를 따른다. 이 저장소에는 해당 호스트를 관리하는 Ansible 인벤토리가 없어 런타임 설치와 서비스 관리는 셸과 systemd로 수행한다.
5. 호스트 재부팅 후 Tailscale과 GPU 서비스가 자동 시작되고 실제 온프레미스 Pod에서 인증 추론이 성공하면 `onprem_gpu_verified=true`로 바꾼다. 시작 예약만 변경되는 plan인지 확인해 적용한다. Scheduler의 대상이 두 예약 모두 이 인스턴스인지 확인한다.

주말과 공휴일을 포함해 매일 한국 시각 09시에 시작하고 18시에 정지한다. 기존 호스트의 재시작을 피하기 위해 초기 user_data는 유지하며 런타임 설치 단계에서 보조 종료 타이머를 매일 18시로 맞춘다. 실행 기간에 만료일은 없다. 3주는 견적 기간이다. systemd의 18시 보조 타이머가 종료를 요청하면 EC2는 stop 상태가 된다. 중지 중에도 볼륨 비용은 발생한다. AWS 수용량 부족이나 서비스 초기화 중에는 Intel CPU가 처리한다.

정지 검증 시 Scheduler 실행 결과와 EC2 상태를 함께 점검한다. 정지 예약이 실패하면 대상 인스턴스만 수동으로 정지한다. 시작 예약을 끌 때는 검증 변수를 false로 되돌린다. 기존 Gemma 인스턴스에는 적용하지 않는다.
