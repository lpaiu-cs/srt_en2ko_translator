# 구독형 모델과 에이전트를 위한 자막 작업 관리 도구

영어 SRT를 한국어로 옮길 때 현재 대화의 에이전트가 직접 작업하거나 로그인된 Codex와 Antigravity CLI에 초안·검수·수정을 맡길 수 있습니다. 이 도구는 강의별 진행 상황, 검수 의견, 수정 전후 문장과 사용량을 로컬 SQLite에 기록합니다. 검수 중에 한쪽 서비스가 멈춰도 완료된 응답을 재사용할 수 있습니다.

한두 문장을 옮길 때보다 같은 용어가 여러 강의에 걸쳐 나오거나, 수정이 원래 의미를 해치지 않았는지 다시 확인할 때 유용합니다. [CS231n 2025 한국어 자막](https://github.com/lpaiu-cs/cs231n_sp25_kor_sub)과 [18강 번역 과정 점검](docs/COURSE_AUDIT.md)에서 실제 사례를 볼 수 있습니다.

## 에이전트로 이어서 작업하기

Python 3.10 이상이면 별도 설치 없이 실행할 수 있습니다. 아래 예시는 `eng`의 영어 자막과 `kor`의 교정본을 새 작업 폴더에 연결합니다. `Lecture 1.srt`에 대응하는 파일은 `Lecture 1.ko.srt`입니다.

```sh
python -m subtitle_translator --work translation_artifacts/local init eng --model agent --no-terms
python -m subtitle_translator --work translation_artifacts/local import-srt kor
python -m subtitle_translator --work translation_artifacts/local --json next --brief
python -m subtitle_translator --work translation_artifacts/local --json queue --kind boundary
python -m subtitle_translator --work translation_artifacts/local --json inspect --lecture 1 --cue 63
```

초안부터 시작하려면 `import-srt`를 건너뛰고 `next --draft-only`를 실행하세요. `next`는 한 묶음의 원문, 지시문, 응답 형식과 작업 ID를 반환합니다. `submit`으로 응답을 저장하고 다시 `next`를 읽으면 됩니다. 이 과정에서 도구가 외부 모델이나 하위 에이전트를 실행하지 않습니다. 가져온 교정본은 검수 전 상태로 보관합니다.

[에이전트 작업 안내](docs/AGENT.md)에 다른 저장소에서 실행하는 방법, 독립 검수, 오류 처리, 한 자막씩 판단을 기록하는 예시가 있습니다.

## 구독 CLI로 한 묶음 시험하기

Windows, macOS, Linux에서 Python 3.10 이상을 사용합니다. 구독 경로는 Python 표준 라이브러리만 사용합니다. 모델을 호출할 때는 사용할 CLI에 미리 로그인하세요. 아래 명령은 저장소 루트에서 실행하며, `eng`는 영어 SRT를 모아 둔 폴더입니다. 한 파일은 폴더 대신 파일 경로를 지정하세요. 기존 명령인 `python -m subtitle_translator.course`도 그대로 동작합니다.

```sh
python -m subtitle_translator quota
python -m subtitle_translator init eng --model gpt-6.3-astra --review-model gpt-6.1-terra
python -m subtitle_translator run --lecture 1 --jobs 1 --draft-only --calls 2
python -m subtitle_translator run --lecture 1 --jobs 1 --calls 4
python -m subtitle_translator report
python -m subtitle_translator usage --lecture 1
```

`translation_artifacts/course/review.html`에서 초안, 수정 후보와 현재 선택된 문장을 비교하세요. `init`은 오프라인으로 실행됩니다. `run`은 지정한 호출 예산 안에서 이어집니다. 기본 수정 모델은 초안 모델이고, 모든 역할의 기본 강도는 `low`입니다.

## CS231n처럼 두 모델이 독립 검수할 때

아래 예시는 Astra 6.3으로 초안과 수정을 작성하고 Terra 6.1과 Neon으로 병렬 검수합니다. `--cross-provider`를 지정하면 두 서비스에 원문, 번역과 검수에 필요한 문맥을 보냅니다. 검수자는 상대 모델의 의견을 보지 않습니다.

```sh
python -m subtitle_translator quota --provider agy
python -m subtitle_translator --work translation_artifacts/cs231n init eng --model gpt-6.3-astra --review-model gpt-6.1-terra --second-review-model gemini-4-neon --repair-model gpt-6.3-astra --cross-provider
python -m subtitle_translator --work translation_artifacts/cs231n run --lecture 1 --draft-only --calls 50
python -m subtitle_translator --work translation_artifacts/cs231n status
```

같은 작업 폴더로 초안을 마치고 `--draft-only`를 빼고 실행하면, 검수자가 이웃 묶음의 한국어 초안도 읽습니다. 호출 전 잔여량 확인 기준은 `--reserve`로 지정합니다. 다른 기기나 작업도 한도를 쓰므로 계정 잔여율 변화만으로 이 작업의 소비량을 계산하지 않습니다.

## 수정과 발행 기준

| 상황 | 처리 |
|---|---|
| 숫자·식별자 표기 차이, 짧은 표시 시간, 줄바꿈 문제 | 검수 화면에 표시합니다. 이 신호만으로 문장을 다시 쓰지 않습니다. |
| 의미 오류 | 지적된 자막과 앞뒤 두 칸 안에서 바뀐 문장과 용례만 제안받습니다. |
| 원문 전사가 불확실함 | 해당 자막을 보호하고 사람의 확인을 기다립니다. |
| 수정이 재검사를 통과하지 못함 | 초안을 유지하고 후보와 기각 근거를 남깁니다. |
| 보류가 있는 강의를 영상과 대조 | `preview --lecture 1`로 검수용 SRT와 보류 목록을 만듭니다. |
| 강의 전체 검증 또는 승인 완료 | `publish --lecture 1`이 번호·시각·용례와 SRT 재파싱을 확인한 뒤 새 판본을 저장합니다. |

에이전트는 `queue --kind changed`로 초안에서 달라진 자막을, `queue --against kor`로 현재 작업과 외부 교정본의 차이를 봅니다. `queue --kind number --against kor`는 수량을 대조합니다. 예를 들어 `540 million`과 `5억 4천만`은 같은 값으로 보고, `5 million`과 `5억`은 확인 후보로 남깁니다. 경고 개수만으로 오역 수를 판단할 수 없습니다.

## 안내 문서

- [구독 CLI 사용법](docs/COURSE.md)에서 용어집, 검수 화면, 승인, 복원과 사용량 해석을 확인하세요.
- [기존 API 번역 명령](docs/API.md)은 별도 패키지와 API 키를 사용합니다. 구독 명령이 실패해도 API로 자동 전환하지 않습니다.
- 개발용 전체 테스트는 `python -m pip install -r requirements.txt` 후 `python -X utf8 -m unittest discover -s tests`로 실행합니다. 외부 모델을 호출하지 않습니다.
