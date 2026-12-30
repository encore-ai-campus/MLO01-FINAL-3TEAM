# L4 추론 서버의 Gemma 4 26B A4B 전환

기존 25GiB 모델 볼륨과 L4 한 장을 사용한다. 감성 분석과 임베딩 서비스는 별도 서버에서 유지한다.

## 모델 준비

- 모델은 [Google QAT 가중치를 변환한 커뮤니티 W4A16 배포본](https://huggingface.co/xbill9/gemma-4-26B-A4B-it-qat-q4_0-w4a16-ct/tree/2096d38dad51a19b8e982b44241c47102a8bbb00)이다. Google 공식 배포본과 구분한다.
- 루트 전용 임시 공간에 고정 리비전의 safetensors 31개와 인덱스, config.json, generation_config.json, tokenizer.json, tokenizer_config.json, processor_config.json, chat_template.jinja를 준비한다. 원격 Python 코드는 실행하지 않는다.
- 교체 전 기존 서비스와 모델의 복구 사본을 검증한다. 공용 캐시의 다른 모델은 지우지 않는다. 인스턴스를 정지하면 임시 NVMe의 복구 파일이 사라진다.
- EBS의 `/srv/models/gemma-26b/model`에 저장하고 인덱스가 가리키는 파일 목록, 크기와 Hub LFS SHA-256 또는 Git blob ID를 다시 검증한다. 완료된 경우에만 `/srv/models/gemma-26b/verified`에 리비전을 기록한다. 컨테이너는 이 디렉터리의 모델을 읽기 전용으로 마운트한다.
- 기존 `/etc/vip-gpu/model.env`의 이미지와 VPN 바인딩은 유지하고 아래 두 값을 적용한다. 기존 TLS 파일과 인증 설정은 변경하지 않는다.

```sh
model=xbill9/gemma-4-26B-A4B-it-qat-q4_0-w4a16-ct
revision=2096d38dad51a19b8e982b44241c47102a8bbb00
```

## 기동과 확인

1. `serve.sh`와 `vip_model_compat.py`를 함께 `/etc/vip-gpu`에 설치한다. 이전 컨테이너는 중지하고 복구를 위해 이름을 변경한다. 기존 서비스 유닛으로 새 컨테이너를 생성한다.
2. 무인증 모델 조회 거부, 인증된 단일 모델 조회, 토큰화, 한국어 분류 JSON, 도구 호출을 점검한다. 4096 토큰과 최대 8개 시퀀스는 기동 옵션이다. 긴 요청 8개 동시 처리를 보장하지 않는다.
3. 이전 배포의 웹과 분류 워커는 기존 모델명을 검증한다. 비스트리밍 요청에 한해 호환 모듈에서 이전 이름을 새 이름으로 변환한다. 기존 호출의 응답에는 요청한 별칭과 실제 모델을 각각 `model`, `served_model`로 표기한다. 새 클라이언트는 모델 목록에서 26B만 확인한다.
4. 실패하면 새 서비스를 중지하고 검증된 기존 가중치, 모델 설정과 기동 파일, 이전 컨테이너를 함께 복구한다. 인증 및 추론 검사를 반복한다.
5. 운영 웹과 분류 워커, 외부 팀 클라이언트가 새 이름으로 이전한 후 구형 별칭 모듈과 기동 인자를 함께 제거한다.
