"""Gemini 분류기(C27, ADR 0048): 묶음 호출, 구조화 출력, 429 대기, 응답 검사. 가짜 HTTP로만 돈다."""

from __future__ import annotations

import json

import httpx
import pytest

from nsm.adapters.classifier.gemini import BATCH, GeminiClassifier
from nsm.ports import AdapterError


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(items):
    text = json.dumps({"items": items})
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def test_batches_texts_and_maps_labels_back() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        seen.append(body)
        assert req.headers["x-goog-api-key"] == "KEY" and "KEY" not in str(req.url)
        n = body["contents"][0]["parts"][0]["text"].count("\n[")
        return _ok(
            [
                {"i": i, "label": "relevant" if i % 2 == 0 else "irrelevant", "confidence": 0.9}
                for i in range(n)
            ]
        )

    c = GeminiClassifier("KEY", "gemini-3.5-flash-lite", client=_client(handler))
    texts = [f"글 {i}" for i in range(BATCH + 3)]
    out = c.classify_many(texts, ["relevant", "irrelevant"], "지시")
    assert len(seen) == 2 and len(out) == BATCH + 3  # 10건 + 3건, 두 요청
    assert [o.label for o in out[:3]] == ["relevant", "irrelevant", "relevant"]
    gen = seen[0]["generationConfig"]
    assert gen["responseMimeType"] == "application/json"
    assert gen["responseJsonSchema"]["properties"]["items"]["items"]["properties"]["label"][
        "enum"
    ] == ["relevant", "irrelevant"]
    assert "지시" in seen[0]["contents"][0]["parts"][0]["text"]


def test_rate_limit_overload_and_network_errors_wait_then_succeed() -> None:
    calls = {"n": 0}
    waits: list[int] = []

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="quota")
        if calls["n"] == 2:
            return httpx.Response(503, text="overloaded")
        if calls["n"] == 3:
            raise httpx.ReadTimeout("slow")
        return _ok([{"i": 0, "label": "irrelevant", "confidence": 0.8}])

    c = GeminiClassifier("K", "m", client=_client(handler), sleep=waits.append)
    assert c.classify("x", ["relevant", "irrelevant"], "q").label == "irrelevant"
    assert calls["n"] == 4 and waits == [20, 40, 60]
    # 4xx(키 오류 등)는 기다리지 않고 바로 실패. retry_waits=()면(doctor) 429도 바로 실패
    calls["n"] = 0
    bad = GeminiClassifier(
        "K", "m", client=_client(lambda r: httpx.Response(400, text="key")), sleep=waits.append
    )
    with pytest.raises(AdapterError, match="400"):
        bad.classify("x", ["a", "b"], "q")
    probe = GeminiClassifier("K", "m", client=_client(handler), sleep=waits.append, retry_waits=())
    with pytest.raises(AdapterError, match="429"):
        probe.classify("x", ["a", "b"], "q")
    assert waits == [20, 40, 60]


def test_persistent_rate_limit_and_bad_responses_raise() -> None:
    c = GeminiClassifier(
        "K", "m", client=_client(lambda r: httpx.Response(429, text="quota")), sleep=lambda s: None
    )
    with pytest.raises(AdapterError, match="429"):
        c.classify("x", ["a", "b"], "q")
    c = GeminiClassifier(
        "K", "m", client=_client(lambda r: httpx.Response(200, json={"candidates": []}))
    )
    with pytest.raises(AdapterError):
        c.classify("x", ["a", "b"], "q")
    # 빠진 번호 → 오류, 모르는 라벨 → 오류(엉뚱한 라벨에 신뢰도를 붙여 저장하지 않는다)
    c = GeminiClassifier(
        "K", "m", client=_client(lambda r: _ok([{"i": 5, "label": "a", "confidence": 1}]))
    )
    with pytest.raises(AdapterError, match="0번"):
        c.classify("x", ["a", "b"], "q")
    c = GeminiClassifier(
        "K", "m", client=_client(lambda r: _ok([{"i": 0, "label": "zzz", "confidence": 2}]))
    )
    with pytest.raises(AdapterError, match="허용되지 않은 라벨"):
        c.classify("x", ["a", "b"], "q")
    c = GeminiClassifier(
        "K", "m", client=_client(lambda r: _ok([{"i": 0, "label": "b", "confidence": 2}]))
    )
    assert c.classify("x", ["a", "b"], "q").confidence == 1.0  # 신뢰도는 0~1로 자른다


# ------------------------------------------------------------------ 실패 문구(C71)

_OVERLOAD = {
    "error": {
        "code": 503,
        "message": "This model is currently experiencing high demand. Spikes in demand are "
        "usually temporary. Please try again later.",
        "status": "UNAVAILABLE",
    }
}
_BAD_KEY = {
    "error": {
        "code": 400,
        "message": "API key not valid. Please pass a valid API key.",
        "status": "INVALID_ARGUMENT",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}
        ],
    }
}


def _fail_text(response: httpx.Response) -> str:
    c = GeminiClassifier(
        "K", "m", client=_client(lambda r: response), sleep=lambda s: None, retry_waits=()
    )
    with pytest.raises(AdapterError) as ei:
        c.classify("x", ["a", "b"], "q")
    return str(ei.value)


def test_overload_json_becomes_short_korean_line_c71() -> None:
    text = _fail_text(httpx.Response(503, json=_OVERLOAD))
    assert text == (
        "Gemini 호출 실패(구글 서버 일시 과부하 · HTTP 503 UNAVAILABLE: "
        "This model is currently experiencing high demand)"
    )
    assert '{ "error"' not in text and '"error"' not in text and len(text) <= 120


def test_rate_limit_json_gets_hint_c71() -> None:
    body = {"error": {"code": 429, "message": "Quota exceeded.", "status": "RESOURCE_EXHAUSTED"}}
    text = _fail_text(httpx.Response(429, json=body))
    assert "구글 요청 한도 초과 · HTTP 429 RESOURCE_EXHAUSTED: Quota exceeded" in text


def test_bad_key_json_keeps_api_key_invalid_token_c71() -> None:
    from nsm.engine.key_watch import looks_like_key_error

    text = _fail_text(httpx.Response(400, json=_BAD_KEY))
    assert text == (
        "Gemini 호출 실패(Gemini 키가 틀림 · HTTP 400 INVALID_ARGUMENT API_KEY_INVALID: "
        "API key not valid)"
    )
    assert looks_like_key_error(AdapterError(text))


def test_non_json_response_keeps_front_part_c71() -> None:
    raw = "<html>\n  <body>Bad   Gateway " + "x" * 300
    text = _fail_text(httpx.Response(502, text=raw))
    assert text.startswith("Gemini 호출 실패(HTTP 502: <html> <body>Bad Gateway xxx")
    assert len(text) < 160  # 앞 120자만
    # 400인데 JSON이 아니어도 키 거절 글자가 있으면 설명과 토큰을 붙인다
    text = _fail_text(httpx.Response(400, text="API key not valid"))
    assert text.startswith("Gemini 호출 실패(Gemini 키가 틀림 · HTTP 400 API_KEY_INVALID: ")


def test_retry_log_uses_same_summary_c71(caplog) -> None:
    waits: list[float] = []
    c = GeminiClassifier(
        "K",
        "m",
        client=_client(lambda r: httpx.Response(503, json=_OVERLOAD)),
        sleep=waits.append,
        retry_waits=(1,),
    )
    with caplog.at_level("WARNING"), pytest.raises(AdapterError):
        c.classify("x", ["a", "b"], "q")
    assert waits == [1]
    assert (
        "Gemini 잠깐 실패(구글 서버 일시 과부하 · HTTP 503 UNAVAILABLE: This model" in caplog.text
    )
    assert '"error"' not in caplog.text
