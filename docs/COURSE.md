# CS231n 강좌 번역

Python 3.10 이상과 macOS 또는 Linux가 필요하다. 저장소 루트에서 `python -m pip install -r requirements.txt`로 설치한다. `python -m subtitle_translator.course`는 기존 API 실행 파일과 분리된 구독 전용 명령이다. 원본 영어 SRT와 기존 한국어 파일을 덮어쓰지 않는다.

## 실행 순서

```bash
course_dir=translation_artifacts/course
python -m subtitle_translator.course quota
python -m subtitle_translator.course --work "$course_dir" init target/cs231n_sp25/eng \
  --model gpt-6.3-astra --effort low --review-model gpt-6.1-terra --review-effort low
python -m subtitle_translator.course --work "$course_dir" status
python -m subtitle_translator.course --work "$course_dir" run --lecture 1 --jobs 1 --calls 4 --reserve 30
python -m subtitle_translator.course --work "$course_dir" report
python -m subtitle_translator.course --work "$course_dir" estimate
```

- `init`은 로컬에서 영어 자막을 색인한다. 파일명의 `Lecture 2` 같은 번호를 우선한다. 번호가 없으면 파일명순으로 번호를 붙인다. 자막 ID가 1부터 시작할 필요는 없다. 전체 강좌의 반복 구절을 후보로 저장한다.
- 인자를 생략한 Codex 기본값은 초안 GPT-6 Luna, 검수·수정 GPT-6.1 Terra, 각각 low, 20블록, 수정 최대 1회다. 6.3 Astra 지원 여부는 현재 PATH에 있는 CLI의 `quota` 출력으로 확인한다. 로그인된 ChatGPT 세션을 쓰며 API 키 로그인은 거부한다. 설치된 CLI에서 지원하지 않는 모델이나 강도면 멈춘다. [모델 선택](https://learn.chatgpt.com/docs/models)과 [비대화형 실행](https://learn.chatgpt.com/docs/non-interactive-mode)을 참고한다.
- `run`은 매번 작업 개수와 호출 수를 제한할 수 있다. `--calls` 기본값은 4다. 유효한 이전 응답을 재사용할 때는 차감하지 않는다. `--cue`와 `--lecture`를 함께 쓰면 해당 자막이 속한 묶음을 고른다. `--group 4`는 초안 4개를 먼저 요청한 뒤 검수해 같은 모델의 연속 호출을 늘린다. 묶음 크기는 `init --pack`에서 조정한다.
- 중지된 작업은 같은 폴더로 다시 `run`한다. 인증·한도·네트워크 오류는 종료 코드 3으로 대기한다. JSON 형식 오류는 예산 내에서 한 번만 다시 요청한다. 동일 요청의 성공 결과가 저장되기 전에 프로세스가 죽으면 해당 호출은 중복될 수 있다. 승인된 결과와 사람의 검수가 필요한 결과는 자동 재번역하지 않는다.
- 로그인 세션과 서비스별 한도는 호출 직전에 확인한다. `--reserve 30`은 조회된 한도 중 하나라도 남은 비율이 30% 이하일 때 새 호출을 막는다. 입력한 비율은 소비 상한이 아니다. 진행 중인 요청, 다른 기기의 사용, 수치 반영 지연이 있다. 별도 크레딧 사용을 원하지 않으면 제공자의 초과 사용 설정과 보유 크레딧 정책도 확인한다. [ChatGPT 크레딧](https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans)과 [Antigravity 요금제](https://antigravity.google/docs/plans/)를 참고한다.

### Antigravity를 쓰는 경우

```bash
agy models
python -m subtitle_translator.course quota --provider agy
python -m subtitle_translator.course --work translation_artifacts/google init target/cs231n_sp25/eng \
  --model gemini-4-hydrogen --review-model gemini-4-neon --effort low --review-effort low
```

[Antigravity CLI](https://antigravity.google/docs/cli/headless/) 1.5.27에서 시험했다. 모델 이름과 강도를 분리해서 입력한다. 검수 모델을 생략하면 같은 Gemini 모델을 새 세션에서 쓴다. `agy usage --json`에서 Gemini 그룹의 주간 및 5시간 한도를 확인할 수 있어야 한다. 다른 서비스로 초안과 원문을 보내려면 두 모델과 `--cross-provider`를 함께 명시한다. 예를 들어 `--model gemini-4-neon --review-model gpt-6.1-terra --cross-provider`로 초기화한다. 실행 실패 시 자동으로 다른 제공자로 전환하지 않는다.

두 클라이언트 모두 허용 목록으로 환경변수를 제한한다. 프롬프트는 표준입력으로 전송하며 임시 폴더에서 도구 사용을 제한한다. CLI의 로컬 인증, 사전 구성한 전역 훅, 제공자의 세션 보관 정책은 각 계정에서 관리한다. 로컬 DB, 검수 HTML, 백업, 승인안에는 강의 본문이 들어 있다. 공유와 보관 권한에 주의한다.

## 개념과 의미 판정

시작 용어집은 [terms.json](../subtitle_translator/course/terms.json)이다. `forms`는 원문 변형, `senses`는 의미 ID별 정의와 승인된 표기다. `targets`의 첫 번째가 권장 표기다. 예를 들어 `bias.additive`는 선형식의 바이어스, `bias.adam`은 모멘트 추정의 편향 보정이다. `class.programming`과 `class.category`는 한국어 표기가 같아도 개념을 분리한다. 긴 복합어를 먼저 찾고 줄바꿈과 자막 경계를 넘는 경우에도 원래 문자 범위를 남긴다. 이 용어집은 초기 기준이며 모든 전공 용어를 포괄하지 않는다.

`discover --count 30`은 반복 구절과 실제 원문을 이용해 검수 모델로 추가 정의와 표기를 제안한다. 결과는 `proposals.json`의 근거를 찾은 항목과 확인하지 못한 항목으로 나뉜다. 자동으로 용어집을 바꾸지 않는다. 사람이 선택한 항목을 별도 JSON으로 작성해 `init`에 같은 모델·강도·묶음 옵션과 `--terms my-terms.json --preview`를 붙여 영향 범위를 본다. 적용 시 `--preview`를 뺀다. 기존 승인 건을 바꾸면 중단한다. 명시적으로 `--allow-locked`를 주면 해당 건을 보관하고 새 판본을 만든다. 이전 설정과 원문으로 다시 색인하면 일치하는 이전 작업을 복원한다.

각 용례에 대해 선택한 의미, 원문의 실제 인용, 번역 자막 번호, 허용 표기와 그 위치를 확인한다. 같은 구절을 두 번 사용한 결과, 누락, 등록되지 않은 의미는 검수 대상으로 남긴다. 음역어와 기술 기호, 숫자·수식, 비교 방향과 부정, 전사 오류는 별도 검수와 사람의 대조가 필요하다. 원문과 실제 설명이 어긋날 때는 영상·슬라이드를 확인한다.

## 검수와 발행

- `report`가 만든 `review.html`을 열면 원문, 한국어, 강의, 상태, 개념과 실제 표기별로 검색할 수 있다. 캐시된 번역을 수정하고 승인 사유를 적은 후 승인안을 내보낸다. `review approvals.json`이 같은 판본인지와 자막·용어 규칙을 다시 확인하고 잠근다. 브라우저에서 내보내기 전에 새로고침하면 미저장 편집이 사라진다.
- `decisions.jsonl`에 원문·용어집 해시, 후보와 선택, 원문 위치, 실제 한국어 구절과 검수 상태를 저장한다. 문자 범위는 유니코드 코드 포인트 기준으로 시작 포함, 끝 제외다. `span`은 줄바꿈이 적용된 결과 기준이다.
- 묶음에서 같은 숫자를 적은 횟수가 줄면 검수 화면에 참고 문구가 나온다. ‘필터와 채널은 각각 32개’처럼 수량을 묶어 표현할 수 있으므로 반복 횟수만으로 발행을 막지 않는다.
- `recheck --lecture 2 --cue 794`는 앞뒤 문맥을 각각 최대 12개로 넓혀 한 번 더 검수한다. 이견을 추가할 수 있으며 기존 보류를 해제하지 않는다. 사람이 보류하려면 `flag issues.json`에 `[{"key":"작업 해시","checksum":"결과 해시","issues":[{"id":794,"reason":"수식과 원문 대조 필요"}]}]` 형식으로 전달한다. 승인 잠금은 보호된다.
- `history`, `rollback 42`, `backup copy.db`로 변경 이력을 보고 특정 작업의 리비전을 복원하거나 DB를 백업한다. 복구할 때에는 빈 작업 폴더에 백업을 `course.db`로 복사한다. 원본 자막도 같은 위치에 보존해야 한다. macOS/Linux의 사용자 권한과 단일 쓰기 잠금을 사용한다. 여러 사용자 간 역할별 접근 제어나 외부 감사 서버는 제공하지 않는다.
- `audit`은 색인된 용례, 실제 연결, 검수 완료 비율, 표기별 빈도를 집계한다. `audit --reference labels.json`에 `[{"lecture":2,"id":"817.35","term":"bias","sense":"additive"}]` 같은 사람이 작성한 독립 정답을 넣으면 검출 재현율과 검증된 결과의 의미 정확도를 계산한다. 정답에 `target`, `span`을 함께 추가하면 위치도 평가한다. 용례 ID는 원문 자막 번호와 자막 안의 문자 시작 위치를 점으로 연결한다. 검수 보류율과 정확도를 같이 확인한다.
- `publish --lecture 1`은 강의 전체가 자동 검증 또는 수동 승인 상태일 때만 발행한다. 강의 번호를 생략하면 전 강의를 검사한다. 입력 해시, 결과 해시, 시간, 순서, 빈 자막, 용어, 줄바꿈과 SRT 재파싱을 검사하고 `releases` 아래 버전 폴더에 쓴다. `complete.json`이 생성된 뒤에만 사용한다. `verify 경로`로 해당 버전의 파일 해시를 재검사할 수 있다.

## 비용 추정 해석

검수 모델을 바꾼 뒤 초안을 재사용하면 `through_review`는 최초 초안 비용까지 포함해 추정한다. `new_calls_only`는 현재 작업에서 새로 호출한 부분만 추정한다. `reused_calls`는 재사용한 표본 수다. 재사용 기록을 남기기 전에 완료한 작업은 남아 있는 호출 내역으로만 집계한다.

`estimate`는 완료 또는 검수 대기 상태인 표본 묶음당 성공한 요청의 평균을 전체에 곱한다. 동일 요청의 로컬 응답 재사용과 서비스의 입력 캐시는 구분한다. 첫 번째는 모델 호출을 생략하며, 두 번째는 사용량에 보고된 캐시 부분만 할인한다. 원문과 프롬프트, 응답 스키마, 모델과 강도가 일치해야 응답을 재사용한다. 서비스 캐시 적중은 보장되지 않는다.

[OpenAI API](https://developers.openai.com/api/docs/pricing), [Codex 초과 크레딧](https://learn.chatgpt.com/docs/pricing), [Google Cloud 글로벌 단가](https://cloud.google.com/model-garden/pricing)를 기준으로 실제 CLI 토큰을 환산한다. Codex 입력에는 캐시가 포함된다. agy에서는 입력과 캐시 읽기를 별도로 합산한다. 두 클라이언트 모두 출력에 포함된 추론량을 중복 합산하지 않는다. 별도 장기 캐시 쓰기, 사람 검수, 실패·한도 대기와 용어 발견은 추정에서 제외한다. 구독액과 실제 결제액은 별개다. 직접 관측한 주간 한도 1%p당 환산 달러를 `estimate --usd-per-point`에 제공한 경우에만 주간 예상치를 표시한다. 서로 다른 서비스에는 하나의 비율을 적용하지 않는다.
