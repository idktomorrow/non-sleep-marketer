"""작업 결과 → 사람이 읽는 한 줄 (배치 C10).

실행 기록·"지금 실행" 알림·로그 파일이 모두 이 문장을 쓴다. 예전에는 `reply: new=0, auto_replied=0, ...`
처럼 내부 값을 그대로 보여 줬다. DB에 남은 예전 형식 줄도 화면에 보일 때 같은 문장으로 바꾼다(`readable`).
"""

from __future__ import annotations

import ast
import re
from typing import Any

PLATFORMS = {"instagram": "인스타그램", "threads": "스레드", "naver_blog": "네이버 블로그"}
TEMPLATES = {"info": "정보형", "list": "리스트형", "compare": "비교형"}
SEP = " · "
MAX_ERRORS_SHOWN = 4  # 실행 기록 요약에 적는 오류 수(넘치면 "외 N건", C69)


def _n(counts: dict[str, Any], key: str) -> int:
    v = counts.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _collect(c: dict[str, Any]) -> list[str]:
    new, dup = _n(c, "new"), _n(c, "duplicate")
    parts = [f"새 자료 {new}개" + (f"(이미 본 자료 {dup}개 뺌)" if dup else "")]
    if "relevant" in c:
        looked = f"{_n(c, 'classified')}개를 살펴 " if _n(c, "classified") else ""
        parts.append(f"{looked}관련 자료 {_n(c, 'relevant')}개")
    if _n(c, "excluded_genre"):
        parts.append(f"후기·일기 {_n(c, 'excluded_genre')}개 제외")
    if _n(c, "excluded_word"):
        parts.append(f"제외어가 든 글 {_n(c, 'excluded_word')}개 뺌")
    if _n(c, "bodies"):
        parts.append(f"원문 {_n(c, 'bodies')}개 읽음")
    if c.get("stopped_note"):  # C66 끄는 중 멈춤: "끄는 중이라 멈춤(원문 읽기, 남은 글 3개)"
        parts.append(str(c["stopped_note"]))
    return parts


# generate가 하루 목표 전에 멈춘 이유(C46). "target_met"(목표 달성)은 덧붙이지 않는다
STOPPED = {
    "no_material": "쓸 자료가 없어 멈춤",
    "cost_cap": "비용 상한",
    "retry_later": "API 장애로 다음 실행에 계속",
}


def _shortfall(c: dict[str, Any]) -> str:
    """목표에 못 미쳐 멈췄으면 "상한 3, 쓸 자료가 없어 멈춤". 예전 기록(target 없음)·목표 달성이면 빈 문자열.

    견주는 값은 하루 누계(`made_today`)다. 앞선 실행이 만든 것이 있으면 "오늘 모두 2개/상한 3"처럼 누계를 같이 쓴다
    (C46 리뷰: 이번 실행 1개만 보고 "3 중 1"로 읽지 않게).
    """
    target, why = _n(c, "target"), STOPPED.get(str(c.get("stopped")))
    if not target or not why:
        return ""
    created = _n(c, "created")
    made = _n(c, "made_today") if "made_today" in c else created
    if made >= target:
        return ""
    if why == STOPPED["no_material"] and _n(c, "material_skipped"):
        why = f"생성 실패로 자료 {_n(c, 'material_skipped')}묶음을 건너뛴 뒤 {why}"
    cap = f"오늘 모두 {made}개/상한 {target}" if made != created else f"상한 {target}"
    return f"{cap}, {why}"


def _generate(c: dict[str, Any]) -> list[str]:
    created, shortfall = _n(c, "created"), _shortfall(c)
    detail = ", ".join(
        f"{label} {_n(c, k)}개"
        for k, label in (("pending_review", "검토 대기"), ("approved", "바로 승인"))
        if _n(c, k)
    )
    # 승인 상태 뒤에 상한과 멈춘 이유(C46). 하나도 못 만든 API 장애도 이유를 보인다(건너뜀이 아니라서)
    inner = SEP.join(x for x in (detail, shortfall) if x)
    head = f"원고 {created}개 만듦" if created else "새 원고 없음"
    parts = [head + (f"({inner})" if inner else "")]
    if templates := c.get("templates"):
        parts.append("형식: " + ", ".join(TEMPLATES.get(t, str(t)) for t in templates))
    if _n(c, "regenerated"):
        parts.append(f"규칙에 걸려 다시 쓴 원고 {_n(c, 'regenerated')}개")
    if c.get("cost_cap_hit") and not shortfall:  # 괄호 안에 이미 "비용 상한"을 적었으면 한 번만
        parts.append("오늘 비용 상한에 닿아 멈춤")
    return parts


def _keyword(c: dict[str, Any]) -> list[str]:
    """키워드 원고(C15): 예) "'치이카와 굿즈' 원고 1개 만듦(검토 대기 1개) · 찾은 새 글 8개, 쓸 만한 자료 3개"."""
    kw = c.get("keyword")
    made = _generate(c)
    if kw:
        made[0] = f"'{kw}' {made[0]}"
    found = f"찾은 새 글 {_n(c, 'new')}개" + (
        f"(이미 본 글 {_n(c, 'duplicate')}개)" if _n(c, "duplicate") else ""
    )
    parts = [*made, f"{found}, 쓸 만한 자료 {_n(c, 'relevant')}개"]
    if _n(c, "excluded_word"):
        parts.append(f"제외어가 든 글 {_n(c, 'excluded_word')}개 뺌")
    return parts


def _publish(c: dict[str, Any]) -> list[str]:
    published, failed = _n(c, "published"), _n(c, "failed")
    done = [f"{published}건 올림" if published else "", f"{failed}건 실패" if failed else ""]
    parts = [", ".join(d for d in done if d) or "올린 글 없음"]
    waits = c.get("waits") or []
    if waits:
        # 올리거나 실패한 곳이 있으면 나머지 플랫폼 이야기다
        label = "안 올린 곳: " if published or failed else "이유: "
        parts.append(label + ", ".join(map(str, waits)))
    return parts


def _reply(c: dict[str, Any]) -> list[str]:
    new = _n(c, "new")
    done = [
        f"{label} {_n(c, k)}개"
        for k, label in (
            ("auto_replied", "자동 답글"),
            ("hidden", "숨김"),
            ("escalated", "사람 확인으로 넘김"),
            ("ignored", "답할 필요 없음(스팸·하루 한도)"),
        )
        if _n(c, k)
    ]
    if new:
        parts = [f"새 댓글 {new}개"]
    elif done:  # 지난번에 처리하다 멈춘 댓글을 이번에 처리했다
        parts = ["새 댓글 없음, 지난번 남은 댓글 처리"]
    else:
        parts = ["새 댓글 없음"]
    if done:
        parts.append(", ".join(done))
    return parts


def _health(c: dict[str, Any]) -> list[str]:
    paused = c.get("paused") or []
    why = c.get("paused_why") or {}
    parts: list[str] = []
    if paused:  # 이유는 멈출 때 저장한 것 그대로(E4). 예전 기록엔 없으면 "이유 미기록"
        names = ", ".join(
            f"{PLATFORMS.get(p, str(p))}({why.get(p, '이유 미기록')})" for p in paused
        )
        parts.append(f"자동 게시·답글 멈춘 곳: {names}")
    else:
        parts.append("로그인 정상")
    if c.get("health_retry"):
        parts.append(
            f"상태 확인 실패(일시적), 다음 점검에서 다시 확인: {', '.join(c['health_retry'])}"
        )
    if c.get("key_alerts"):  # C53: API 키 만료·자동 확인 알림
        parts.append(f"API 키 알림: {', '.join(map(str, c['key_alerts']))}")
    return parts


def _metrics(c: dict[str, Any]) -> list[str]:
    parts = [f"게시물 지표 {_n(c, 'posts')}개, 계정 지표 {_n(c, 'accounts')}개 읽음"]
    if _n(c, "page_retried"):  # C52: 글 페이지가 안 열려 한 번 더 읽어 성공한 수
        parts.append(f"페이지 오류로 다시 읽음 {_n(c, 'page_retried')}개")
    if c.get("reread"):  # C44 한 번 다시 읽기: "인스타그램 지표 다시 읽기 N/63"
        parts.append(str(c["reread"]))
    if c.get("stopped_note"):  # C47 끄는 중 멈춤: "끄는 중이라 멈춤(남은 곳: 스레드)"
        parts.append(str(c["stopped_note"]))
    return parts


def _weekly(c: dict[str, Any]) -> list[str]:
    parts = [f"지난 7일 게시물 {_n(c, 'posts')}개 정리"]
    if c.get("file"):
        parts.append(f"파일 {c['file']}")
    return parts


def _maintenance(c: dict[str, Any]) -> list[str]:
    parts = []
    if c.get("backup"):
        parts.append(f"데이터 백업 {c['backup']}({c.get('backup_mb', 0)}MB)")
        if _n(c, "backups_removed"):
            parts.append(f"오래된 백업 {_n(c, 'backups_removed')}개 지움")
    if c.get("copy_ok") is True:
        parts.append(f"복사: {c.get('copy_dir', '')}")
    elif c.get("copy_ok") is False:
        parts.append(f"복사 실패: {c.get('copy_error', '')}")
    if _n(c, "runs_pruned"):
        parts.append(f"오래된 실행 기록 {_n(c, 'runs_pruned')}줄 정리")
    if _n(c, "sources_blanked"):
        parts.append(f"관련 없는 자료 {_n(c, 'sources_blanked')}건 본문 비움")
    if _n(c, "sources_pruned"):
        parts.append(f"오래된 자료 판정 기록 {_n(c, 'sources_pruned')}줄 정리")
    if _n(c, "failures_pruned"):
        parts.append(f"오래된 실패 기록 {_n(c, 'failures_pruned')}줄 정리")
    if _n(c, "qa_pruned"):
        parts.append(f"오래된 문서 질문 기록 {_n(c, 'qa_pruned')}개 정리")
    if _n(c, "evidence_pruned"):
        parts.append(f"오래된 실패 증거 {_n(c, 'evidence_pruned')}개 지움")
    if _n(c, "media_removed"):
        parts.append(f"이미지 {_n(c, 'media_removed')}개 폴더 정리({c.get('media_mb', 0)}MB)")
    if _n(c, "leftover_pubs"):
        parts.append(f"폐기된 원고의 게시 대기 {_n(c, 'leftover_pubs')}줄 정리")
    if _n(c, "unverified_pubs"):
        parts.append(f"확인 안 된 게시 {_n(c, 'unverified_pubs')}줄 정리")
    return parts or ["정리할 것 없음"]


def _index(c: dict[str, Any]) -> list[str]:
    parts = [
        f"조각 {_n(c, 'chunks')}개, 벡터 없음 {_n(c, 'without_vector')}개, 이번에 보냄 {_n(c, 'sent')}개"
    ]
    if c.get("by_source"):
        parts.append(f"출처별 {c['by_source']}")
    if c.get("seconds") is not None:
        parts.append(f"{c['seconds']}초")
    if _n(c, "deleted_files"):
        parts.append(f"지운 파일 {_n(c, 'deleted_files')}개")
    if c.get("note"):
        parts.append(str(c["note"]))
    return parts


_JOBS = {
    "collect": _collect,
    "generate": _generate,
    "keyword": _keyword,
    "publish": _publish,
    "reply": _reply,
    "health": _health,
    "metrics": _metrics,
    "weekly_report": _weekly,
    "maintenance": _maintenance,
    "index": _index,
}


def _plain(key: str, value: Any) -> str:
    """문장 함수가 없는 잡(새로 더했는데 빠뜨린 경우)의 값. 목록 표기([…])는 풀어 쓴다."""
    if isinstance(value, list | tuple):
        value = ", ".join(map(str, value)) or "없음"
    return f"{key} {value}"


def describe(
    job: str,
    skipped: str = "",
    counts: dict[str, Any] | None = None,
    errors: list[str] | None = None,
) -> str:
    """예: "새 댓글 없음 · 인스타그램 요청 제한으로 쉬는 중(02:56 이후 다시)"."""
    if skipped:
        return f"건너뜀: {skipped}"
    c = counts or {}
    fn = _JOBS.get(job)
    parts = (
        fn(c)
        if fn
        else [_plain(k, v) for k, v in c.items() if k not in ("rate_limited", "stalls", "slow")]
    )
    for key in ("rate_limited", "stalls", "slow"):  # 여러 작업이 붙이는 문장 목록
        if extra := c.get(key):
            parts.extend(map(str, extra))
    text = SEP.join(p for p in parts if p) or "바뀐 것 없음"
    if errors:
        # 오류는 전부 적는다(C69: 2번째 스레드 오류가 장애 화면에서만 보였다). 끝없이 길어지지 않게 앞 몇 건만
        shown = SEP.join(errors[:MAX_ERRORS_SHOWN])
        if len(errors) > MAX_ERRORS_SHOWN:
            shown += f"{SEP}외 {len(errors) - MAX_ERRORS_SHOWN}건"
        text += f"{SEP}오류 {len(errors)}건: {shown}"
    return text


# 오류 문자열의 예외 클래스("PlatformError: ")·영어 플랫폼 이름("threads")·꼬리의 "(증거: …)"(C45).
# 엔진은 "threads 게시 실패: PlatformError: threads: …"처럼 앞에 말을 붙이기도 해서, 맨 앞과 ": " 뒤를 모두 본다
_EXC = re.compile(r"(?:^|(?<=: ))[A-Z][A-Za-z0-9]*(?:Error|Exception|Timeout|Exceeded): ")
_PL = "|".join(PLATFORMS)
_PLATFORM = re.compile(rf"^({_PL})\b")
_INNER_PLATFORM = re.compile(rf"(?<=: )(?:{_PL}): ")
_EVIDENCE = re.compile(r"\s*\(증거: [^()]*\)")
_ERR_TAIL = re.compile(rf"({re.escape(SEP)}오류 \d+건: )(.*)$", re.S)


def friendly_error(err: str) -> str:
    """화면용 오류 한 줄. 저장·로그 글은 그대로 두고 보여 줄 때만 쓴다(증거 id·예외 이름은 기록에 남는다).

    - "PlatformError: threads: 게시를 확인하지 못함(…) (증거: threads-2026…)" → "스레드: 게시를 확인하지 못함(…)"
    - "threads 게시 실패: PlatformError: threads: 끊김" → "스레드 게시 실패: 끊김"
    증거 id는 장애 화면 "자세히"에 있다. 모르는 모양은 그대로 둔다.
    """
    text = _EVIDENCE.sub("", _EXC.sub("", str(err).strip()))
    if m := _PLATFORM.match(text):
        text = PLATFORMS[m.group(1)] + text[m.end() :]
        # 앞에서 이미 플랫폼을 말했으면 안쪽 "threads: "는 뺀다
        text = _INNER_PLATFORM.sub("", text)
    return text


def readable_error_tail(text: str) -> str:
    """ "… · 오류 n건: <오류> · <오류> · 외 n건" 줄의 오류 부분만 friendly_error로(화면용).
    오류마다 따로 다듬는다(C69): `_PLATFORM`은 맨 앞만 보므로 통째로 넘기면 둘째 오류가 영어로 남는다."""

    def tidy(e: re.Match[str]) -> str:
        return e.group(1) + SEP.join(friendly_error(x) for x in e.group(2).split(SEP))

    return _ERR_TAIL.sub(tidy, text, count=1)


# 예전 형식: "reply: new=0, auto_replied=0, rate_limited=['…'] / 오류 1건: …" 또는 "publish: 건너뜀 (…)"
_LEGACY = re.compile(
    r"^(?P<job>[a-z_]+): (?P<body>.*?)(?: / 오류 (?P<n>\d+)건: (?P<err>.*))?$", re.S
)
_PAIR = re.compile(r"(\w+)=(.*?)(?=, \w+=|$)", re.S)


def readable(job: str, message: str | None) -> str:
    """실행 기록 한 줄을 화면용으로. 예전 형식이면 새 문장으로 바꾸고, 오류 꼬리는 사람 말로(C45)."""
    if not message:
        return ""
    return readable_error_tail(_readable(job, message))


def _readable(job: str, message: str) -> str:
    m = _LEGACY.match(message)
    if not m or m["job"] != job:
        return message
    body = m["body"]
    errors = [m["err"]] * int(m["n"]) if m["err"] else []
    if body.startswith("건너뜀 (") and body.endswith(")"):
        return describe(job, skipped=body[len("건너뜀 (") : -1])
    if body == "변화 없음":
        return describe(job, counts={}, errors=errors)
    counts = _legacy_counts(body)
    return describe(job, counts=counts, errors=errors) if counts else message


def _legacy_counts(body: str) -> dict[str, Any]:
    """ "k=v, k=v" → dict. 값은 예전 summary()가 f"{k}={v}"로 쓴 것이다.

    - 목록은 repr이라 literal_eval로 읽는다. 목록 글자 안에 ", x="가 있으면 잘린 조각을 다음 조각과 이어 다시 읽는다.
    - 따옴표 없는 글자(file=weekly-….md)는 literal_eval이 못 읽으니 글자 그대로 둔다.
    """
    pairs = _PAIR.findall(body)
    counts: dict[str, Any] = {}
    i = 0
    while i < len(pairs):
        key, raw = pairs[i]
        raw = raw.strip()
        j = i
        while raw[:1] in "[('\"{" and j + 1 < len(pairs) and not _parses(raw):
            j += 1
            raw = f"{raw}, {pairs[j][0]}={pairs[j][1].strip()}"
        counts[key] = ast.literal_eval(raw) if _parses(raw) else raw
        i = j + 1
    return counts


def _parses(raw: str) -> bool:
    try:
        ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return False
    return True
