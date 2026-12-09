"""인스타그램 인사이트 글 해석(C44, ADR 0069). 실제 화면 글은 2026-11-11 시험 계정 글 하나에서 가져왔다."""

from __future__ import annotations

import pytest

from nsm.adapters.drivers.aside import AsideError
from nsm.adapters.platforms.aside_common import PlatformError
from nsm.adapters.platforms.instagram import (
    InstagramAdapter,
    ig_number,
    parse_insights,
    views_pending,
)

# /insights/media/<id>/ 페이지 main의 innerText 원문(계정 정보 없음). 맨 앞 "0"은 조회수 제목 앞에 붙은 숫자,
# "홈 6 · 프로필 4"는 조회수가 나온 곳별 숫자다. 예전 정규식은 맨 앞 "0"을 조회수로, "게시물 반응 0"을 좋아요로 읽었다
REAL_2026_11 = """0
조회수
조회수
10
팔로워
100%
팔로워가 아닌 사람
0%
홈
6
프로필
4
조회한 사람
4
반응
반응
--
게시물 반응
0
좋아요
0
댓글
0
저장
0
공유
0
참여한 계정
--
프로필
프로필 활동
0
프로필 방문
0
외부 링크 누름
0
비즈니스 주소 누름
0
팔로우
0
광고
이 게시물 홍보하기"""


def test_real_screen_reads_name_then_number() -> None:
    assert parse_insights(REAL_2026_11) == {
        "views": 10,
        "reach": 4,
        "likes": 0,
        "comments": 0,
        "saves": 0,
        "shares": 0,
    }


def test_real_screen_with_nonzero_reactions() -> None:
    text = REAL_2026_11.replace(
        "게시물 반응\n0\n좋아요\n0\n댓글\n0", "게시물 반응\n5\n좋아요\n3\n댓글\n2"
    )
    got = parse_insights(text)
    assert (got["views"], got["likes"], got["comments"]) == (
        10,
        3,
        2,
    )  # 반응 합계(5)를 좋아요로 읽지 않음


def test_old_number_then_name_order() -> None:
    got = parse_insights("3\n조회수\n5\n좋아요\n1\n댓글\n0\n저장\n2\n공유")
    assert got == {"views": 3, "reach": None, "likes": 5, "comments": 1, "saves": 0, "shares": 2}


def test_same_line_pairs() -> None:
    got = parse_insights("조회수 1,234\n조회한 사람 1.2천\n좋아요 3만")
    assert (got["views"], got["reach"], got["likes"]) == (1234, 1200, 30000)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("1,234", 1234),
        ("1.2천", 1200),
        ("3만", 30000),
        ("1.5K", 1500),
        ("2M", 2_000_000),
        ("12", 12),
    ],
)
def test_units(raw: str, want: int) -> None:
    assert ig_number(raw) == want


def test_missing_items_are_none_not_zero() -> None:
    got = parse_insights("조회수\n7\n좋아요\n2")
    assert got == {
        "views": 7,
        "reach": None,
        "likes": 2,
        "comments": None,
        "saves": None,
        "shares": None,
    }
    assert parse_insights("")["views"] is None
    assert parse_insights("0")["views"] is None  # 여는 중에 먼저 보이는 "0"만 있는 글


def test_one_number_belongs_to_one_item() -> None:
    # "좋아요 4 댓글": 4는 좋아요 것이다. 댓글이 이름 앞 숫자로 4를 다시 집지 않는다
    got = parse_insights("조회수\n9\n좋아요\n4\n댓글")
    assert (got["likes"], got["comments"]) == (4, None)


def test_labels_must_match_whole_piece() -> None:
    got = parse_insights("조회수\n8\n공유하기\n3\n댓글 달기\n2")
    assert (got["shares"], got["comments"]) == (None, None)


def test_percent_is_not_a_number() -> None:
    assert parse_insights("조회수\n100%\n5")["views"] is None


class _Repl:
    def __init__(self, data) -> None:
        self.data = data

    def available(self) -> bool:
        return True

    def run(self, body, args=None, files=None):
        if isinstance(self.data, AsideError):
            raise self.data
        return self.data


def _adapter(clock, data) -> InstagramAdapter:
    return InstagramAdapter("@nonsleepmarketer", clock, repl=_Repl(data))


def test_adapter_parses_raw_text(clock) -> None:
    m = _adapter(clock, {"text": REAL_2026_11, "insights": True, "comments": 3}).read_post_metrics(
        "P1"
    )
    assert (m.views, m.reach, m.likes, m.comments, m.saves, m.shares) == (10, 4, 0, 0, 0, 0)


def test_adapter_falls_back_to_dom_comment_count(clock) -> None:
    m = _adapter(clock, {"text": "조회수\n7\n좋아요\n2", "comments": 3}).read_post_metrics("P1")
    assert (m.views, m.likes, m.comments, m.saves) == (7, 2, 3, None)


def test_views_missing_fails_and_saves_evidence(clock, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    page = {"url": "https://www.instagram.com/insights/media/1/", "text": "0"}
    a = _adapter(clock, {"text": "", "insights": False, "comments": 0, "page": page})
    with pytest.raises(PlatformError) as ei:
        a.read_post_metrics("P1")
    assert ei.value.kind == "ui_changed"
    assert "조회수를 못 찾음" in str(ei.value)
    assert ei.value.evidence_dir and "증거:" in str(ei.value)


def test_reach_without_views_is_impossible(clock, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    a = _adapter(clock, {"text": "조회수\n0\n조회한 사람\n4\n좋아요\n0", "comments": 0})
    with pytest.raises(PlatformError) as ei:
        a.read_post_metrics("P1")
    assert ei.value.kind == "ui_changed"
    assert "조회한 사람 4" in str(ei.value)


def test_zero_views_with_zero_reach_is_kept(clock) -> None:
    m = _adapter(clock, {"text": "조회수\n0\n조회한 사람\n0", "comments": 0}).read_post_metrics(
        "P1"
    )
    assert (m.views, m.reach) == (0, 0)


def test_dash_keeps_its_slot_so_values_do_not_shift() -> None:
    # 지금 화면에서 한 칸이 "--"여도 앞 우선으로 뒤집혀 값이 한 칸씩 밀리지 않는다(리뷰 지적)
    i = REAL_2026_11.rindex("공유\n0")
    text = REAL_2026_11[:i] + "공유\n--" + REAL_2026_11[i + len("공유\n0") :]
    got = parse_insights(text)
    assert (got["views"], got["reach"], got["shares"]) == (10, 4, None)


def test_unit_followed_by_letters_is_not_a_unit() -> None:
    assert parse_insights("조회수\n4 만들기")["views"] == 4
    assert parse_insights("조회수\n3 천천히")["views"] == 3


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("조회수\n0\n좋아요\n3", "좋아요 3인데 조회수 0"),
        ("조회수\n0\n저장\n1", "저장 1인데 조회수 0"),
    ],
)
def test_zero_views_with_reactions_is_impossible(clock, tmp_path, monkeypatch, text, why) -> None:
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    with pytest.raises(PlatformError) as ei:
        _adapter(clock, {"text": text, "comments": 0}).read_post_metrics("P1")
    assert why in str(ei.value)


# 12-06 03:21(Dgjk6ywI9e6)·12-08 03:27(Dgpb4yxnY_L) 증거와 같은 모양: 인사이트는 열렸고 조회수가 집계 전(--)
PENDING = """0
조회수
조회수
--
조회한 사람
--
반응
반응
--
게시물 반응
0
좋아요
0
댓글
0
저장
0
공유
0
참여한 계정
--"""


def test_views_pending_is_recorded_as_none_without_evidence_c67(
    clock, tmp_path, monkeypatch, caplog
) -> None:  # (6)
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    page = {"url": "https://www.instagram.com/insights/media/1/", "text": PENDING}
    a = _adapter(clock, {"text": PENDING, "insights": True, "comments": 0, "page": page})
    with caplog.at_level("INFO"):
        m = a.read_post_metrics("P1")
    assert (m.views, m.reach, m.likes, m.comments, m.saves, m.shares) == (None, None, 0, 0, 0, 0)
    assert "인사이트 조회수 집계 전(--), 다음 실행에 다시 읽음: P1" in caplog.text
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]  # 증거 폴더 없음


def test_pending_views_with_reactions_is_still_ui_changed_c67(
    clock, tmp_path, monkeypatch
) -> None:  # (7)
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    text = PENDING.replace("좋아요\n0", "좋아요\n2")
    a = _adapter(clock, {"text": text, "insights": True, "comments": 0})
    with pytest.raises(PlatformError) as ei:
        a.read_post_metrics("P1")
    assert ei.value.kind == "ui_changed" and "조회수를 못 찾음" in str(ei.value)


@pytest.mark.parametrize("text", ["", "0"])
def test_empty_or_loading_text_is_still_ui_changed_c67(
    clock, tmp_path, monkeypatch, text
) -> None:  # (8)
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    page = {"url": "https://www.instagram.com/insights/media/1/", "text": text}
    a = _adapter(clock, {"text": text, "insights": True, "comments": 0, "page": page})
    with pytest.raises(PlatformError) as ei:
        a.read_post_metrics("P1")
    assert ei.value.kind == "ui_changed" and "조회수를 못 찾음" in str(ei.value)
    assert ei.value.evidence_dir and "증거:" in str(ei.value)


def test_views_pending_needs_all_three_conditions_c67() -> None:  # (9)
    got = parse_insights(PENDING)
    assert views_pending(PENDING, got)
    # ① 조회수 값이 있으면 아니다
    assert not views_pending(PENDING, {**got, "views": 0})
    # ② 화면이 열리지 않음: 빈 글, 조회수 없음, 조회수 뒤가 "--"가 아님, 조회한 사람 없음
    assert not views_pending("", parse_insights(""))
    assert not views_pending("0", parse_insights("0"))
    no_views = PENDING.replace("조회수", "다른 항목")
    assert not views_pending(no_views, parse_insights(no_views))
    no_reach = PENDING.replace("조회한 사람", "다른 항목")
    assert not views_pending(no_reach, parse_insights(no_reach))
    # ③ 반응이 1 이상이면 아니다(항목마다)
    for key in ("reach", "likes", "comments", "saves", "shares"):
        assert not views_pending(PENDING, {**got, key: 1}), key
    # 반응 칸까지 전부 "--"면 덜 열린 화면일 수 있다(리뷰 반영): 집계 전이 아니다
    all_dash = PENDING.replace("좋아요\n0", "좋아요\n--").replace("저장\n0", "저장\n--")
    assert not views_pending(all_dash, parse_insights(all_dash))
    for key in ("likes", "comments", "saves", "shares"):
        assert not views_pending(PENDING, {**got, key: None}), key


def test_all_dash_screen_is_still_ui_changed_c67(clock, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NSM_HOME", str(tmp_path))
    text = "\n".join(
        [
            "조회수",
            "--",
            "조회한 사람",
            "--",
            "좋아요",
            "--",
            "댓글",
            "--",
            "저장",
            "--",
            "공유",
            "--",
        ]
    )
    a = _adapter(clock, {"text": text, "insights": True, "comments": 0})
    with pytest.raises(PlatformError) as ei:
        a.read_post_metrics("P1")
    assert ei.value.kind == "ui_changed"
