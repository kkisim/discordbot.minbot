# discordbot.minbot

유튜브 음악 재생과 메이플스토리/FC 온라인/롤(LoL) 데이터 조회를 한 봇에 담은 Discord 봇입니다. 프리픽스(!)와 슬래시 명령을 모두 지원하며 패널 버튼으로 재생/스킵/반복/셔플을 제어할 수 있습니다. 포트폴리오용으로 주요 명령과 설정 방법을 정리했습니다.

## 핵심 기능
- 음악: 유튜브 링크/검색 → 대기열 재생, 패널 버튼(재생·스킵·정지·반복·셔플·대기열 표시)
- 메이플스토리: 기본 정보, 능력치, 장비/스킬, V/HEXA 코어, 월드별 참고 시세 비교
- FC 온라인: 기본 정보, 최고 등급, 최근 경기/전적, 거래, 메타데이터, 선수 검색
- 롤(LoL): 소환사 최근 5경기 요약, 솔로/자유 랭크 정보, OP.GG 링크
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

4) `.env.example`을 `.env`로 복사하고 본인 앱의 `APPLICATION_ID`와 재발급받은 `DISCORD_TOKEN`을 넣은 뒤 실행합니다. 사용하지 않는 API 키와 `ALLOWED_ROLE`은 비워 두세요. 실제 토큰이나 쿠키는 GitHub에 올리지 마세요.
```
python bot.py
```

### 환경 변수 예시 (.env)
```
DISCORD_TOKEN=your_discord_bot_token
NEXON_API_KEY=your_nexon_open_api_key
FIFA_API_KEY=your_fifa_fc_online_api_key
RIOT_API_KEY=your_riot_api_key
LOL_DEFAULT_REGION=kr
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
| !search <키워드> / /search query | 검색어 | 유튜브 검색 5개 표시 + 버튼 선택 |
| !choose <번호> / /choose index | 번호 | 최근 검색 결과에서 선택해 대기열 추가 |

음악 패널은 디스코드 서버마다 한 개를 사용합니다. 곡이 바뀌면 같은 메시지의 제목, 요청자, 다음 곡과 재생 상태를 갱신합니다. 정지하거나 마지막 곡이 끝나면 패널을 삭제합니다.

### 본인 전용 웹 옥션 매물 조회

`/실매물`에서 월드와 정확한 아이템 이름을 입력합니다. 디스코드 앱 소유자만 호출할 수 있습니다. 팀 앱은 팀 소유자만 허용합니다. 다른 사람에게는 검색 결과가 표시되지 않습니다. 선택한 월드에서 개당 가격이 낮은 순서로 최대 5건을 보여 주며, 매물에 따라 스타포스·잠재·에디셔널·추가 옵션도 표시합니다. 최저가는 응답에 들어 있는 일치 매물 기준입니다.

1. Windows PC에 Chrome을 설치하고 `python -m pip install -r requirements-local.txt`를 실행합니다. 로컬 환경 변수에 `MINBOT_LOCAL_AUCTION=1`을 설정한 뒤 봇을 시작합니다.
2. 디스코드에서 `/옥션연결`을 실행하면 민봇 PC에 전용 크롬 창이 열립니다. 브라우저 확장이나 별도 MCP 서버는 필요 없습니다.
3. 전용 창에서 [공식 웹 옥션](https://auction.maplestory.nexon.com/)에 직접 로그인하고 캐릭터를 선택합니다. [넥슨 안내](https://maplestory.nexon.com/Guide/N23GameInformation/Articles/394)에 따르면 넥슨 OTP 이용 계정과 200레벨 이상 캐릭터가 필요하고 웹 검색은 하루 100회로 제한됩니다.
4. 창을 유지한 채 디스코드에서 `/실매물`을 선택하고 월드와 아이템 이름을 입력합니다. 예를 들어 월드는 루나, 이름은 몽환의 벨트입니다. 조회할 월드에 조건을 충족하는 캐릭터가 필요합니다. 명령을 다시 쓰기까지 5초를 기다려 주세요.

민봇은 Windows의 `%LOCALAPPDATA%\Minbot\MapleAuction\ChromeProfile`에 전용 Chrome 프로필을 유지합니다. 평소 쓰던 넥슨 계정으로 로그인할 수 있습니다. 기존 임시 창에서 저장한 정보는 이전하지 않으므로 처음 한 번은 전용 창에서 직접 로그인하세요. 이후 `/옥션연결`로 같은 프로필을 엽니다. 넥슨에서 세션을 만료시키거나 브라우저 종료 시 로그인 정보가 지워지면 다시 인증해야 합니다. 연결을 해제하려면 전용 창에서 넥슨 로그아웃을 하세요. 프로필 폴더는 공유하지 마세요.

[Maple Auction MCP](https://github.com/oyc0401/maple-auction-mcp)의 검색 규격을 활용한 비공식 기능입니다. 넥슨의 공식 승인 여부는 확인되지 않았습니다. 선택한 월드에서 처음 발견한 200레벨 이상 캐릭터로 검색합니다. 조회 코드는 옥션 주소에서만 실행하며 브라우저가 직접 인증 요청을 처리합니다. 봇은 평소 크롬 프로필의 로그인 정보를 읽거나 쿠키를 파일로 내보내지 않습니다. 기존 확장 프로그램은 사용 중지해도 됩니다.

### 메이플 월드별 참고 시세

[넥슨의 메이플스토리 Open API 목록](https://openapi.nexon.com/game/maplestory/)에서 경매장 매물 조회 API는 확인되지 않았습니다. 봇은 서버 관리자가 기록한 가격과 선택적으로 연결한 외부 API의 단가를 구분해 표시합니다. 등록한 데이터가 없다면 가격을 표시하지 않습니다. 현재 매물은 [공식 웹 옥션](https://auction.maplestory.nexon.com/)에서 직접 확인하세요. [넥슨 이용 안내](https://maplestory.nexon.com/Guide/N23GameInformation/Articles/394)

| 명령 | 동작 |
| --- | --- |
| `!경매 루나 몽환의 벨트` | 루나 월드에서 해당 아이템 검색 |
| `!경매 몽환의 벨트` | 등록된 모든 월드의 가격을 낮은 순으로 비교 |
| `/msauc` | 아이템 이름을 입력하고 필요하면 14개 월드 중 하나를 선택 |
| `/시세등록` | 서버 관리 권한이 있는 사용자가 월드별 단가를 메소로 기록. 0을 입력하면 삭제 |

기록은 디스코드 서버별로 분리되며 `BOT_STATE_FILE` 옆의 `maple_prices.sqlite3`에 저장됩니다. 아이템명은 공백을 무시해 비교합니다. 장비 옵션이 다르면 이름에 옵션을 함께 적어 구분하세요.

외부 제공처가 있다면 `MAPLE_PRICE_API_URL`에 사용 권한이 있는 HTTPS 주소를 지정합니다. 봇이 GET 요청에 `item_name`과 선택 인자 `world_name`을 보냅니다. 넥슨 키나 디스코드 정보는 전송하지 않습니다. 아래는 **연동 형식 예시**이며 실제 시세가 아닙니다. `updated_at`은 유닉스 초입니다.

```json
{"items":[{"world_name":"루나","item_name":"예시 아이템","unit_price":12000,"updated_at":1767225600}]}
```

### 메이플스토리 캐릭터 조회 (NEXON_API_KEY 필요)
!msbasic, !msstat, !mspop, !msequip, !msskill, !mslink, !mspet, !msandroid, !msbeauty, !msvmatrix, !mshexa, !mshexastat, !msdojo, !msotherstat

### FC 온라인 (FIFA_API_KEY 필요)
!fcbasic, !fcmax, !fcmatch, !fctrade, !fcmatchdetail, !fcplayer, !fcmeta

### 롤 (RIOT_API_KEY 필요)
!lol / !전적 / !롤전적 — 최근 5경기 요약 + 랭크 정보, 기본 지역은 LOL_DEFAULT_REGION(기본 kr), 소환사명 또는 `이름#태그` 지원

### 기타
!ping, !helpme, !미개, !매국

## 운영 팁
- 패널 버튼은 슬래시/프리픽스 모두 사용 가능하며, 슬래시 응답은 기본 ephemeral
- Railway에서는 Dockerfile로 워커 1개를 실행하고 Variables에 새 DISCORD_TOKEN을 등록합니다. 기본 앱 ID는 1583421239026786367입니다. Gateway 방식이므로 공개 키는 사용하지 않습니다.
- Discord 개발자 포털의 Bot 설정에서 Message Content Intent를 켜야 합니다. 음악 재생에는 음성 채널 연결 및 발언 권한이 필요합니다.
- 재배포 후 상태를 유지하려면 minbot 사용자가 쓸 수 있는 볼륨을 연결하고 BOT_STATE_FILE을 해당 경로로 지정합니다.
- API 호출 실패 시 응답 메시지에 원인/가이드가 포함됨
