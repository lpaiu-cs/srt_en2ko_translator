# 기존 API 번역 명령

단일 파일과 폴더를 OpenAI API로 번역할 때 쓰는 별도 경로입니다. API 사용료가 발생할 수 있습니다. 구독 CLI로 강좌를 관리하려면 [작업 관리 안내](COURSE.md)를 이용하세요.

Python 3.10 이상에서 저장소 루트를 작업 폴더로 사용합니다. 가상 환경에서 `python -m pip install -r requirements.txt`를 실행하고, `.env.example`을 `.env`로 복사해 `OPENAI_API_KEY`를 설정하세요. 기존 설정 파일이 있으면 키만 확인하세요.

### 단일 파일 번역
하나의 SRT 파일을 번역할 때 사용합니다.
```bash
python srt_en2ko_translator.py input.srt -o output.ko.srt
```

### 폴더 일괄 번역 (배치 처리)
폴더 내의 모든 SRT 파일을 한 번에 번역합니다. 강의 영상이나 시리즈물 번역 시 용어의 일관성을 유지하는 데 유리합니다.
```bash
python batch_translate_srt.py ./eng_subtitles_folder --skip-existing --recursive
```

생성된 `*.ko.srt`는 입력에서 제외합니다. 파일 실패 시 종료 코드 `1`을 반환하며,
인증·잔액 소진·요청 설정 오류는 즉시 중단합니다. 원문 폴백이 남은 번역은 완료 파일로 저장하지 않습니다.
`--skip-existing`은 파일 존재 여부만 확인하므로, 이전 버전이 만든 불완전한 결과는 직접 검토해야 합니다.

[개발자 가이드](DEVELOPER_GUIDE.md)에서 API 설정, 프롬프트, 품질 검사와 평가 도구를 확인할 수 있습니다.
