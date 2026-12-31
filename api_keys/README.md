# API Keys 관리 폴더

`api-track` 모드 등 수집 API 키를 로컬에서 모아 관리하는 폴더입니다.

1. 이 폴더의 `.env` 파일을 메모장이나 에디터로 엽니다.
2. 사용할 API 키를 입력하고 저장합니다.
   ```dotenv
   APIFY_TOKEN=apify_api_...
   ```
3. 아래 명령으로 정상 인식 여부만 확인합니다 (키 값은 화면에 출력되지 않습니다).
   ```powershell
   .\collectors\collector.ps1 api-track --dry-run
   ```

> `api_keys/.env` 및 기타 로컬 파일은 루트 `.gitignore`로 Git 추적에서 제외됩니다.
> Gemini 영상분석 키는 기존대로 `analyzers/.env`에서 관리합니다.
