# 운영자 계정 로컬 테스트

운영자 계정과 세션은 PostgreSQL의 별도 DB에 저장한다. 기존 상담사 DB를 연결하는 `DATABASE_URL`과 별도로 운영자 DB의 `TICATS_OPERATOR_DATABASE_URL`을 지정한다.

## 운영자 계정 생성

별도로 만든 빈 PostgreSQL DB의 접속 주소와 로컬 Django 비밀 키를 환경 변수에 설정한 뒤, 저장소 최상위에서 실행한다.

```sh
export DJANGO_SECRET_KEY='로컬 개발 전용 비밀 키'
export TICATS_OPERATOR_DATABASE_URL='postgresql://USER:PASSWORD@127.0.0.1:PORT/OPERATOR_DB'
export TICATS_OPERATOR_CONSOLE_ENABLED=1
python src/backend/manage.py migrate platform_operators --database=operators
python src/backend/manage.py create_platform_operator operator@ticats.example
```

계정 생성 명령이 비밀번호와 확인 값을 입력받는다. 비밀번호는 12자 이상으로 설정한다.

## 로컬에서 접속

```sh
python src/backend/manage.py collectstatic --noinput
python src/backend/manage.py runserver 127.0.0.1:18085 --noreload
```

[운영자 로그인](http://127.0.0.1:18085/operator-console/login/)에서 생성한 계정으로 로그인한다. 상단의 **로그아웃**을 누르면 운영자 세션이 만료된다. [기존 로그인 화면](http://127.0.0.1:18085/login/)의 **운영자 백오피스** 링크를 눌러 같은 운영자 로그인 화면으로 이동할 수 있다. 상담사는 기존 로그인 폼을 사용한다.

`TICATS_OPERATOR_CONSOLE_ENABLED`를 설정하지 않으면 운영자용 경로는 비활성화된다.
