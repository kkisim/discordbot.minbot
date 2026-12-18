# discordbot.minbot

YouTube와 SoundCloud 음원을 디스코드 음성 채널에서 재생하는 음악봇입니다.

## 핵심 기능
- 음악: 유튜브 링크/검색 → 대기열 재생, 패널 버튼(재생·스킵·정지·반복·셔플·대기열 표시)
- 제어 제한: 역할 제한(ALLOWED_ROLE), 대기열 제한(MAX_QUEUE, MAX_PER_USER), 쿨다운(CMD_COOLDOWN)
- 상태 저장: `bot_state.json`에 대기열과 반복·셔플 설정을 저장합니다. 음악 패널은 실행 중에만 유지됩니다.

## 음악봇을 로컬에서 실행하는 이유

무료 호스팅 환경에서는 YouTube가 로그인을 요구하거나 음원 주소에 HTTP 403을 반환했고, JavaScript 처리 중 프로세스가 종료되기도 했습니다. 이 프로젝트는 Windows PC에서 yt-dlp로 재생 가능 여부를 먼저 검사하고 FFmpeg로 음원을 디코딩합니다. 실제 테스트에서는 공개 YouTube 영상의 오디오를 확인했지만 영상, 네트워크, 서비스 정책에 따라 결과가 달라집니다.

- 로컬 실행 중에는 같은 토큰으로 배포한 호스팅 봇을 중지하세요. PC가 절전 상태가 되거나 실행 창을 닫으면 음악도 멈춥니다.
- `MINBOT_VERIFY_YOUTUBE=1`을 설정하면 형식을 먼저 검사합니다. 재생 시작에 시간이 더 걸릴 수 있습니다.
- 로그인 요청, 시간 초과, 재생 주소 오류가 발생하면 공개 SoundCloud 음원을 찾습니다. 원곡과 다른 버전이 선택될 수 있습니다. 직접 검색은 `!p sc: Ado 唱`처럼 입력합니다.
- 음성 채널에서 `!소리테스트`를 입력하면 2초간 테스트음이 나옵니다. 볼륨은 `BOT_VOLUME_DB`로 조절합니다.

## 빠른 시작
1) Python 3.11+ 권장, 가상환경 생성 후 활성화
```
python -m venv .venv
.\.venv\Scripts\activate
```
2) 패키지 설치
```
python -m pip install -r requirements.txt
```
3) PC에 [Node.js](https://nodejs.org/) 22 이상과 FFmpeg를 준비합니다. 패키지의 FFmpeg도 대체 실행 파일로 사용할 수 있습니다. [yt-dlp JavaScript 지원 안내](https://github.com/yt-dlp/yt-dlp/wiki/EJS)를 참고하세요.

4) `.env.example`을 `.env`로 복사하고 본인 앱의 `APPLICATION_ID`와 재발급받은 `DISCORD_TOKEN`을 넣은 뒤 실행합니다. 역할 제한을 사용하지 않으면 `ALLOWED_ROLE`은 비워 두세요. 실제 토큰이나 쿠키는 GitHub에 올리지 마세요.
```
python bot.py
```

### 환경 변수 예시 (.env)
```
DISCORD_TOKEN=your_discord_bot_token
ALLOWED_ROLE=
MINBOT_VERIFY_YOUTUBE=1
BOT_VOLUME_DB=-9
MAX_QUEUE=30
MAX_PER_USER=10
CMD_COOLDOWN=2.0
BOT_STATE_FILE=bot_state.json
DELETE_COMMANDS=true
```

## 명령어 모음
프리픽스 `!`와 동일한 슬래시 명령을 함께 제공합니다.

### 음악
| 명령 | 인자 | 설명 |
| --- | --- | --- |
| !소리테스트 / /soundtest | – | 테스트음 재생 |
| !join / /join | – | 내 음성 채널로 봇 호출 |
| !leave / /leave | – | 봇 퇴장, 대기열 초기화 |
| !play / !p / /play | 곡명, 유튜브 URL, sc: 검색어 | 대기열 추가 후 재생 |
| !stop / /stop | – | 재생 중지 + 대기열 삭제 |
| !pause / /pause · !resume / /resume | – | 일시정지/재개 |
| !skip / /skip | – | 현재 트랙 스킵 |
| !queue / /queue | – | 대기열 출력 |
| !clear / /clear | – | 대기열 비우기 |
| !panel / /panel | – | 기존 패널을 지우고 현재 채널 맨 아래로 이동 |
| !move <src> <dst> / /move src dst | 번호 | 대기열 순서 변경(1-based) |
| !remove <index> / /remove index | 번호 | 특정 트랙 제거 |
| !search <키워드> / /search query | 검색어 | 유튜브 검색 결과 표시 + 버튼 선택 |
| !choose <번호> / /choose index | 번호 | 최근 검색 결과에서 선택해 대기열 추가 |

음악 패널은 디스코드 서버마다 한 개를 사용합니다. 곡이 바뀌면 같은 메시지의 제목, 요청자, 다음 곡과 재생 상태를 갱신합니다. 정지하거나 마지막 곡이 끝나면 패널을 삭제합니다.

## 운영 팁
- 패널 버튼은 슬래시/프리픽스 모두 사용 가능하며, 슬래시 응답은 기본 ephemeral
- Railway에서는 Dockerfile로 워커 1개를 실행하고 Variables에 새 DISCORD_TOKEN을 등록합니다. 기본 앱 ID는 1583421239026786367입니다. Gateway 방식이므로 공개 키는 사용하지 않습니다.
- Discord 개발자 포털의 Bot 설정에서 Message Content Intent를 켜야 합니다. 음악 재생에는 음성 채널 연결 및 발언 권한이 필요합니다.
- 재배포 후 상태를 유지하려면 minbot 사용자가 쓸 수 있는 볼륨을 연결하고 BOT_STATE_FILE을 해당 경로로 지정합니다.
