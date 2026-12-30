# V.I.P AWS 인프라

팀 저장소에서 AWS 인프라 정의와 검증 코드를 관리한다. 각 스택은 독립된 S3 상태를 사용한다. 저장소의 예시 값은 모의 테스트 전용이다.

## 로컬 검증

저장소 루트에서 실행한다. AWS 로그인이나 운영 설정은 필요 없다.

```bash
bash infra/aws/ops/check.sh
```

- Git, Bash, Python 3.10 이상, Ruby와 기본 YAML 라이브러리, Gitleaks, Terraform을 사용한다. CI 기준 버전은 Gitleaks 8.30.1, Terraform 1.17.3이다. AWS 공급자 버전과 체크섬은 스택별 `.terraform.lock.hcl`에 고정한다.
- 임시 디렉터리에 공개 후보 파일과 워크플로 3개를 복사해 Gitleaks, 셸 문법, 경로 필터, 설정 생성과 초기화 보호 로직을 검사한다. 이후 형식 검사, 원격 백엔드를 끈 초기화, `validate`, 모의 공급자 기반 `test`를 실행한다.
- 공급자 다운로드에는 네트워크가 필요하다. 로컬 미러가 있다면 `TF_CLI_CONFIG_FILE`에 미러 설정 파일 경로를 지정한다. 운영 변수와 AWS 인증 정보는 검증용 Terraform에 전달하지 않는다.
- `develop` 대상 PR과 푸시에서 `infra/aws/**` 또는 `infra-validate.yml`, `develop-local.yml`, `ghcr-web-pilot.yml` 변경 시 인프라 검증이 실행된다. 검증 작업에는 저장소 읽기 권한만 부여한다. AWS 인증, 상태 조회, 배포 단계는 없다.
- 위 경로만 바뀐 `develop` 푸시는 두 릴리스 워크플로를 건너뛴다. 다른 경로가 포함되면 기존 배포 검사 절차가 유지된다. 기존 PR 검사 조건도 유지한다.

## 스택과 의존 관계

| 스택 | 역할 | 별도 입력 및 선행 조건 |
| --- | --- | --- |
| [bootstrap](bootstrap/) | GitHub OIDC와 조회 전용 검증 역할 | `github_subject`에 저장소 주체를 지정한다. 신뢰 조건은 해당 주체의 `develop` 브랜치로 제한한다. |
| [web](web/) | 서울 리전의 두 가용 영역에 VPC, ALB, SSM 관리 프록시를 구성하고 서울과 미국 동부 버지니아 북부에 ACM 인증서를 요청한다. | `domain`, `ami_id`, `vpc_cidr`, `subnet_cidrs`를 사용한다. `validation` 출력으로 외부 DNS에서 인증서를 검증한다. |
| [edge](edge/) | CloudFront와 WAF에서 ALB로 HTTPS 요청을 전달한다. ALB는 원본 호스트와 전용 헤더가 일치해야 전달하며 기본 응답은 403이다. | `domain`과 web의 ALB, 대상 그룹, 발급 완료된 인증서 2개가 필요하다. 원본 및 서비스 DNS 연결은 외부에서 관리한다. |
| [gpu](gpu/) | GPU 인스턴스, 암호화된 25 GiB 모델 볼륨, 매일 시작·정지 일정을 관리한다. 인스턴스와 모델 볼륨에 삭제 방지를 설정한다. | web의 `gpu_network` 출력을 `network`로 전달한다. `ami_id`, `gpu_type`, `onprem_gpu_verified`를 확인한다. |

공통 입력은 `account`, `bucket`, `project`, `environment`다. 스택별 `inputs.tfvars.example`에는 가상 값만 둔다. 실제 입력, 계정 및 리소스 식별자, IP, DNS 레코드, 인증서, 키, 모델 설정, 계획 파일과 상태 출력은 접근을 제한한 저장소 밖 경로에서 관리한다. 원본 인증용 헤더가 상태에 포함되므로 상태와 계획 원문도 공개하지 않는다.

## 기존 운영 환경 연결 시 확인 사항

1. 담당자가 기존 계정, 버킷, 환경과 입력을 대조한다. S3 백엔드는 서울 리전, 암호화, 잠금 파일을 사용한다. 기본 워크스페이스와 기존 키 `<stack>/terraform.tfstate`, 리소스 이름 및 `for_each` 키를 보존한다.
2. 운영자 전용 `bash infra/aws/ops/init-existing.sh <stack>`은 `TF_VAR_account`와 `TF_VAR_bucket`을 사용한다. 호출 계정, 버킷 소유자, 비어 있지 않은 기존 상태 객체를 확인하고 초기화한다. CI, 기존 로컬 상태 또는 별도 워크스페이스가 감지되면 중단한다. 실패 시 새 상태 생성이나 상태 이전을 시도하지 않는다.
3. 운영 계획 검토는 별도 승인 후 진행한다. 예상 밖의 생성·삭제·교체, 권한 확대, 네트워크 변경이 보이면 중단한다. 로컬 테스트는 실제 운영 환경과의 일치 여부를 확인하지 않는다.

## 호스트에서 별도로 준비할 항목

- **프록시** 초기 구성은 `/readyz`에 200, 나머지 요청에 503을 반환한다. 사설 `UPSTREAM_IP`를 지정한다. `render.py proxy-http` 출력은 `http` 영역에 한 번만, `render.py proxy` 출력은 각 `server` 영역에 포함한다. 두 설정을 함께 적용한다. [측정 및 복구 방법](WEB_LATENCY.md)을 참고한다. 신뢰 인증서와 `$vip_host`를 별도로 준비하고 내부 리스너에서 TLS와 실제 요청을 확인한다.
- **GPU 통신** `python3 infra/aws/ops/render.py gpu`는 Tailscale의 `GPU_IP`, `NAMESPACE`, `TF_VAR_environment`로 단일 대상의 TCP 443 송신 정책을 생성한다. 각 생성 명령은 출력을 저장소 밖 보호된 파일로 리다이렉트한다. 생성만으로 설정이 적용되지는 않는다.
- **GPU 서비스** 모델 볼륨과 임시 NVMe 마운트, 모델 파일, TLS 키와 인증서, `model.env`, `inference.env`를 별도로 준비한다. `serve.sh`, `vip_model_compat.py`, `scratch.sh`, `vip-gemma.service`, `vip-stop.*`은 호스트에 별도 설치한다. Docker 저장 경로를 변경하는 `scratch.sh`는 기존 데이터가 없는 전용 호스트에서만 사용한다.
- **일정** 온프레미스 인증 추론과 재부팅 후 서비스 기동을 확인하기 전에는 `onprem_gpu_verified = false`를 유지한다. 활성화 시 매일 한국 시간 09시에 시작하고 18시에 정지한다. 호스트의 보조 정지 타이머는 별도다. 읽기 전용 `ops/gpu-status.sh`는 `TF_VAR_account`, `TF_VAR_environment`, `TF_VAR_project`, `GPU_ID`로 대상과 일정을 확인한다.

### 지식 문서 업로드와 WAF 본문 크기

[S3 임시 업로드](policy-upload/README.md)는 아래 WAF 예외와 독립적으로 동작한다. 웹에 버킷을 지정하면 파일만 S3로 보내고 큐 저장 후 삭제한다.

기본값 `policy_upload_size_exception=false`는 기존 AWS 관리형 규칙을 유지한다. [AWS 관리형 공통 규칙](https://docs.aws.amazon.com/waf/latest/developerguide/aws-managed-rule-groups-baseline.html)은 본문 8,192바이트 초과 요청을 차단한다. 애플리케이션의 파일 한도 20MiB와 별도이며 multipart 헤더도 요청 본문에 포함된다.

이 옵션은 CloudFront 요금제를 전환하지 않는다. 현재 운영 플랜으로는 활성화할 수 없다. WAF의 문자열·라벨·정규식 조건이 모두 지원되는지 먼저 확인해야 한다. 모의 공급자 테스트는 요금제 자격을 판정하지 않는다.

활성화된 구성에서는 관리형 그룹에서 본문 크기 규칙만 Count로 처리하고 뒤따르는 규칙에서 해당 라벨이 붙은 요청을 다시 차단한다. 예외는 등록과 개정의 정확한 경로에 대한 multipart POST로 한정한다. 나머지 관리형 검사, 요청 빈도 제한, 앱의 관리자 인증, CSRF 및 파일 검증은 유지한다. 파일 형식 전체를 허용하는 별도 Allow 규칙은 만들지 않는다.

운영 승인 후 적용 계획에서 WAF 규칙 외 변경이 없는지 확인한다. 활성화 시에는 관리형 규칙과 후속 차단을 함께 반영한다. 비로그인 요청은 웹 인증에서 거절되어야 하며 파일 등록 성공은 별도 인증 시험으로 확인한다. 원복은 옵션을 false로 되돌려 두 변경을 함께 제거한다.

### 상담사 RAG와 카테고리 분류의 GPU 공유

Gemma 서버는 `--max-num-seqs 8`로 기동한다. 기존 컨테이너를 시작하면 이전 인수가 유지된다. 한도 변경 시 유지보수 시간에 서비스를 정지하고 기존 컨테이너와 실행 파일을 백업한 뒤 새 실행 파일로 컨테이너를 다시 생성한다. 실제 인수, 인증된 모델 조회, 첫 분류와 RAG 응답을 확인한다. 실패하면 서비스를 정지하고 백업한 컨테이너와 실행 파일을 함께 복원한다.

웹의 규정 검색은 같은 PostgreSQL 주 DB에 연결하는 모든 프로세스에서 GPU 호출을 합계 7건으로 제한한다. 카테고리 분류는 이 제한을 거치지 않는다. 남은 한 자리는 다른 GPU 호출도 사용할 수 있어 분류 전용 예약을 보장하지 않는다.

- 각 추론 호출은 독립적인 자동 커밋 세션에서 PostgreSQL 권고 잠금 하나를 얻는다. 추론 중 트랜잭션을 유지하지 않는다. 세션 종료 시 잠금이 해제된다. 트랜잭션 풀링을 거치지 않는 연결이 필요하다.
- 대기 중인 세션까지 포함해 웹 프로세스당 최대 7개의 추가 DB 연결이 필요하다. 획득 대기 한도는 10초이며 DB 오류 시 우회 호출하지 않는다. `policy_gpu_wait`와 분류 라우팅 지표를 함께 확인한다.
- 신규 Pod로 교체가 끝나야 모든 웹 요청이 공유 제한에 참여한다. 애플리케이션과 GPU 서버 변경은 별도로 배포한다.

[Gemma 4 26B A4B 준비와 확인 절차](gpu/MODEL.md)
