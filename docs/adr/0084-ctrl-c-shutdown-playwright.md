# 0084. Ctrl+C로 끌 때 Playwright 자식은 Ctrl+C를 받지 않게 띄우고, 수집은 끄는 중이면 바로 멈춘다

- 상태: 채택(배치 C66 지시)
- 날짜: 2026-12-06
- 결정한 사람: 선웅제(배치 C66 지시로 전달)
- 관련: ADR 0054(장애 분류), C33(중단 기록), C47(끌 때 대기·지표 중단), `docs/known-gaps.md` 4절, 운영 로그 2026-11-27 00:20~00:29

## 배경

2026-11-27 00:20 자료 모으기(collect) 중에 `nsm run`을 Ctrl+C로 끄자 끝내기가 멈췄다. 결국 작업 관리자에서 강제로 끝냈다(00:29 재시작). 운영 로그 순서:

1. 00:20:20 Ctrl+C. 닫기 잡이 작업 스레드에 줄을 섰다.
2. 수집은 구글 뉴스 RSS를 계속 읽었다(지연 대기 `time.sleep`이 끄는 중을 보지 않음).
3. 00:20:58 `Page.goto: Target page, context or browser has been closed`, 00:21:04 `Connection closed while reading from the driver`. 수집은 죽은 드라이버를 상대로 주제×탭마다 계속 시도했다.
4. 00:22:50 "브라우저 닫기가 150초 안에 끝나지 않아…" 뒤 `scheduler.shutdown(wait=True)`가 끝나지 않는 수집 잡을 기다렸다.

원인은 둘이다.

- **Windows 콘솔 Ctrl+C는 같은 콘솔의 모든 프로세스에 간다.** Playwright가 띄운 node 드라이버와 Chromium도 받아 파이썬보다 먼저 죽는다. Playwright 파이썬 패키지는 드라이버를 `asyncio.create_subprocess_exec(..., startupinfo=...)`로 띄우고 `creationflags`를 열어 주지 않는다(`playwright/_impl/_transport.py`).
- **수집이 끄는 중을 보지 않는다.** 작업 스레드는 하나다. 닫기 잡(`runtime.close_on_worker`)은 돌던 수집 잡 뒤에 줄을 서므로, 수집이 끝나지 않으면 닫기도 돌지 못한다.

## 선택지

1. **Playwright 내부 패치**: `create_subprocess_exec`에 `CREATE_NEW_PROCESS_GROUP`을 끼운다. 동작은 확실하지만 Playwright 버전이 바뀌면 깨진다.
2. **"Ctrl+C 무시" 콘솔 속성 상속(OS 공식 API)**: `SetConsoleCtrlHandler(NULL, TRUE)`가 켜는 속성은 그 뒤 만든 자식 프로세스에 상속된다. 띄우는 순간만 켰다가 끈다. Playwright 내부에 기대지 않는다. 다만 켜 둔 아주 짧은 순간의 Ctrl+C는 파이썬도 못 받는다.
3. **끌 때 작업 스레드 강제 중단**: 파이썬은 스레드를 밖에서 죽일 수 없다.
4. **150초 대기 줄이기**: 원인이 아니다. 줄여도 `shutdown(wait=True)`가 끝나지 않는 수집을 기다린다.

## 결정

2를 고르고 수집에 끄는 중 확인을 넣는다. 150초는 안전망으로 둔다.

- (a) `nsm/pw_launch.spawn_ignoring_ctrl_c(fn)`
  - win32면 모듈 잠금 안에서 `SetConsoleCtrlHandler(None, True)` → `fn()` → `finally`에서 `(None, False)` 순서로 부른다. 잠금이 필요한 이유는 프로세스 전역 속성이라 수집 스레드와 카드 렌더 스레드가 엇갈리면 안 되기 때문이다.
  - 켜지 못하면(반환 0) 경고 한 줄만 남기고 그대로 띄운다.
  - 쓰는 곳은 `PlaywrightDriver._ensure`(`sync_playwright().start()`와 `launch_persistent_context(..., handle_sigint=False)` 둘 다)와 `HtmlCardRenderer._ensure_browser`(`start()`와 `launch(handle_sigint=False)`)다.
  - 이 헬퍼는 render와 adapters 어느 쪽에도 속하지 않는 작은 모듈에 둔다. render가 adapters를 import하지 않게 하기 위해서다.
  - 자식은 Ctrl+C를 받지 않으므로 끌 때 우리 `close()`가 닫는다.
- (b) 끊긴 드라이버를 기억한다. 페이지 동작 예외에 `Connection closed`·`has been closed`가 있으면 다음처럼 처리한다.
  - `_dead`를 표시하고 조용히 닫은 뒤 `DriverDisconnectedError("브라우저가 끊겼습니다")`(`DriverUnavailableError`의 하위)를 던진다.
  - 죽은 연결에는 `context.close()`를 보내지 않는다.
  - 다음 `_ensure`가 다시 띄운다.
  - 웹 소스는 끊김을 받으면, 끄는 중이면 모은 것만 돌려주고 멈춘다. 아니면 경고 뒤 다음 화면으로 간다(다음 `goto`가 다시 띄운다, 리뷰 반영: 처음엔 예외를 넘겨 그 소스에서 모은 것까지 버렸다).
- (c) 끄는 중이면 수집을 바로 멈춘다.
  - `Pacer`는 `stop_event.wait(delay)`로 기다려 Ctrl+C 순간 깨어난다.
  - 네이버·커뮤니티 소스는 주제·탭 반복 앞과 대기 직후에 멈춘다. 원문 읽기(`fetch_body`)도 열지 않는다.
  - `run_collect`는 소스 사이, 분류 전과 한 건씩 재시도 중, 원문 읽기 항목 사이, 구체 사실 판정 전에 `is_interrupted`를 본다. 멈추면 `ok=False`·`interrupted=True`와 "끄는 중이라 멈춤(…)"을 남긴다. 지표(C47)와 같은 규칙이다. 그래서 실행 기록은 "중단", 알림은 없고, 다음 따라잡기가 이어서 한다.
  - 끊겨서 못 읽은 원문은 `body=failed`로 닫지 않는다(다음 수집에서 다시 읽음).
- (d) `CLOSE_WAIT_S = 150`과 `close_on_worker`의 `shutdown(wait=True)`는 그대로 둔다. 수집이 바로 멈추면 닫기도 바로 돈다. 150초 경고가 또 찍히면 다른 원인이다.

## 결과

- 확인(2026-12-06, 별도 NSM_HOME·포트 8766·드라이런)
  - 네이버 검색 중 진짜 콘솔 Ctrl+C로 3회 껐다. 1.0초, 1.1초, 1.1초 만에 끝났고 남은 node·Chromium은 없었다.
  - 로그에 `Connection closed`·`has been closed`·150초 줄은 없었다.
  - 같은 콘솔에서 브라우저만 띄운 비교 실험도 했다. 헬퍼를 쓰면 Ctrl+C 뒤에도 브라우저가 응답했고(`evaluate=2`), 안 쓰면 Ctrl+C 뒤 결과를 적지도 못했다.
  - 콘솔 속성 방식이 실제로 먹어서 대안(새 프로세스 그룹)으로 바꾸지 않았다.
- 한계
  - 속성을 켜 둔 동안(드라이버·브라우저를 띄우는 시간, 보통 1~2초, 첫 실행·백신 검사로 느리면 더 길다)에 누른 Ctrl+C는 무시된다. 다시 누르면 된다.
  - 끝나면 속성을 무조건 "받음"으로 되돌린다. Windows에는 이 속성을 읽는 API가 없어, nsm은 처음부터 Ctrl+C를 받는 프로세스로 켠다고 가정한다.
  - 드라이버(node)만 죽고 Chromium이 남는 경우는 닫지 못한다. 그 Chromium이 수집 프로필을 잡고 있으면 다음 띄우기가 실패해 수집이 경고로 남는다(이번 확인에서는 생기지 않았다). 죽은 연결에도 `_pw.stop()`은 부른다. Playwright 동기 API는 띄운 스레드에 묶여 있어 다른 스레드로 돌리거나 시간 제한을 걸 수 없고, 건너뛰면 같은 스레드에서 다시 띄울 때 문제가 될 수 있다.
  - Aside CLI 호출(`adapters/drivers/aside*`)은 이번에 바꾸지 않았다(C33대로 "중단"으로 기록).
  - 구글 뉴스 RSS는 손대지 않았다. 끄는 중이면 지연 없이 남은 주제를 빠르게 읽고 끝난다(몇 초).
- 카드 렌더러가 브라우저를 못 띄우면 드라이버를 멈추고 비운다(리뷰 반영, 원래부터 있던 누수지만 이제 남은 드라이버가 Ctrl+C로도 안 꺼져서).
- 다시 볼 조건: 150초 경고가 다시 찍히거나, Playwright가 드라이버 생성 옵션을 열어 주면 (a)를 그쪽으로 바꾼다.
