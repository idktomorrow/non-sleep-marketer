"""C73: 성과 화면의 "무엇이 잘 됐나" 절(피드백 상태 카드, 주제·형식·훅 표, 표본 부족 표시)."""

from __future__ import annotations

from tests.app.test_dashboard import env  # noqa: F401  픽스처 재사용
from tests.engine.test_feedback_c73 import publish


def test_performance_shows_feedback_card_and_thin_rows(env) -> None:  # noqa: F811
    repo = env["repo"]
    cfg = env["holder"]["cfg"]
    for i in range(5):
        publish(repo, cfg, f"d{i}", "핸드드립", "threads", 100, 2, "info", "짧은 훅\n본문")
    publish(repo, cfg, "b0", "원두", "instagram", 40, 1, "list", "가" * 50)
    env["state"].clock.advance(minutes=1)
    html = env["client"].get("/performance").text
    assert "무엇이 잘 됐나 (최근 28일)" in html
    assert "성과 피드백" in html and "꺼짐" in html
    assert "꺼짐: 최근 28일 반응 11건 &lt; 50" in html  # 이유 문장(자동 이스케이프)
    assert "반응 11 / 50" in html and "표본 5건 이상 주제 1개 / 2개" in html
    for title in ("주제별", "형식별", "첫 줄(훅) 길이별"):
        assert f"<h3>{title}</h3>" in html
    assert "리스트형" in html and "41자 이상" in html and "20자 이하" in html
    # 원두(1건)는 표본 부족, 핸드드립(5건)은 아님
    body = html.split("<h3>주제별</h3>")[1].split("<h3>")[0]
    bean = body.split("원두")[0].rsplit("<tr", 1)[1]
    drip = body.split("핸드드립")[0].rsplit("<tr", 1)[1]
    assert 'class="thin"' in bean and "표본 부족" in body.split("원두")[1].split("</td>")[0]
    assert 'class="thin"' not in drip
    assert "2.0%" in body  # 핸드드립 10/500


def test_topic_thin_mark_uses_pooled_count_like_generation(env) -> None:  # noqa: F811
    """리뷰: 주제 표의 "표본 부족"은 두 플랫폼 합산 게시 수로(생성과 같은 기준)."""
    repo = env["repo"]
    cfg = env["holder"]["cfg"]
    for i in range(3):
        publish(repo, cfg, f"t{i}", "원두", "threads", 100, 1)
        publish(repo, cfg, f"i{i}", "원두", "instagram", 10, 1)
    env["state"].clock.advance(minutes=1)
    html = env["client"].get("/performance").text
    body = html.split("<h3>주제별</h3>")[1].split("<h3>")[0]
    assert 'class="thin"' not in body and "표본 부족" not in body  # 플랫폼별 3건씩이지만 합산 6건
    assert "원두 1.8%" in html  # 카드에 생성이 보는 합산 참여율(6/330)
