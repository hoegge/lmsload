import email.message
import io
import json
import urllib.error

import pytest

import lmsload


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def test_normalize_server_url_adds_scheme():
    assert lmsload.normalize_server_url("localhost:1234") == "http://localhost:1234"


def test_normalize_server_url_strips_whitespace_and_trailing_slash():
    assert lmsload.normalize_server_url("  http://example.com/  ") == "http://example.com"


def test_normalize_server_url_keeps_existing_scheme():
    assert lmsload.normalize_server_url("https://example.com") == "https://example.com"


def test_format_model_name_with_and_without_key():
    model = {"display_name": "Qwen", "key": "qwen-2.5"}
    assert lmsload.format_model_name(model) == "Qwen (qwen-2.5)"
    assert lmsload.format_model_name({"display_name": "Llama"}) == "Llama"
    assert lmsload.format_model_name({}) == "unknown"


def test_format_size():
    assert lmsload.format_size({"size_bytes": 5 * 1024 ** 3}) == "[5.0GB]"
    assert lmsload.format_size({}) == ""
    assert lmsload.format_size({"size_bytes": 0}) == ""


def test_is_model_loaded():
    model = {"loaded_instances": [{"id": "a:0"}]}
    assert lmsload.is_model_loaded(model, {"a:0"}) is True
    assert lmsload.is_model_loaded(model, set()) is False


def test_format_capabilities():
    caps = {"capabilities": {"vision": True, "trained_for_tool_use": True}}
    assert lmsload.format_capabilities(caps) == [("Vision", 7), ("Tools", 8)]
    assert lmsload.format_capabilities({}) == []


def test_fetch_models_extracts_loaded_instance_ids(monkeypatch):
    payload = {"models": [
        {"key": "a", "loaded_instances": [{"id": "a:0"}]},
        {"key": "b", "loaded_instances": []},
    ]}
    monkeypatch.setattr(lmsload.urllib.request, "urlopen", lambda *a, **k: FakeResponse(payload))
    models, loaded_ids = lmsload.fetch_models("http://example.test")
    assert [m["key"] for m in models] == ["a", "b"]
    assert loaded_ids == {"a:0"}


def test_api_post_raises_on_http_error_with_body_detail(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", email.message.Message(), io.BytesIO(b'{"error": "model not found"}')
        )

    monkeypatch.setattr(lmsload.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ConnectionError, match="HTTP 409: model not found"):
        lmsload.api_post("http://example.test", "/api/v1/models/load", {"model": "m"})


def test_api_get_raises_on_http_error(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", email.message.Message(), None)

    monkeypatch.setattr(lmsload.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ConnectionError, match="HTTP 500"):
        lmsload.api_get("http://example.test", "/api/v1/models")


def test_api_post_raises_when_unreachable(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(lmsload.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ConnectionError, match="Cannot reach"):
        lmsload.api_post("http://example.test", "/x")


def test_get_current_server_clamps_index():
    cfg = {"servers": ["a", "b"], "current_index": 5}
    assert lmsload.get_current_server(cfg) == "b"


def test_get_current_server_defaults_when_empty():
    assert lmsload.get_current_server({"servers": []}) == lmsload.DEFAULT_HOST


def test_format_loaded_status_lists_names_and_falls_back_to_ids():
    models = [{"key": "a", "display_name": "A", "loaded_instances": [{"id": "a:0"}]}]
    assert lmsload.format_loaded_status({"a:0"}, models) == "Loaded: A"
    assert lmsload.format_loaded_status(set(), models) == "No model loaded"
    assert lmsload.format_loaded_status({"ghost:1"}, models) == "Loaded: ghost:1"


MODELS = [
    {"key": "qwen-7b", "display_name": "Qwen", "size_bytes": 7},
    {"key": "kimi-k2", "display_name": "Kimi", "size_bytes": 30},
    {"key": "alpha", "size_bytes": None},
]


def sort_index(label):
    return [mode[0] for mode in lmsload.SORT_MODES].index(label)


def test_filter_and_sort_unsorted_keeps_server_order_and_copies():
    result = lmsload.filter_and_sort(MODELS)
    assert result == MODELS
    assert result is not MODELS


def test_filter_and_sort_matches_display_name_and_key_case_insensitively():
    assert [m["key"] for m in lmsload.filter_and_sort(MODELS, "KIMI")] == ["kimi-k2"]
    assert [m["key"] for m in lmsload.filter_and_sort(MODELS, "7b")] == ["qwen-7b"]
    assert [m["key"] for m in lmsload.filter_and_sort(MODELS, "alp")] == ["alpha"]
    assert lmsload.filter_and_sort(MODELS, "nomatch") == []


def test_filter_and_sort_by_name():
    result = lmsload.filter_and_sort(MODELS, sort_index=sort_index("name"))
    assert [m["key"] for m in result] == ["alpha", "kimi-k2", "qwen-7b"]


def test_filter_and_sort_by_size_largest_first_with_missing_size_last():
    result = lmsload.filter_and_sort(MODELS, sort_index=sort_index("size"))
    assert [m["key"] for m in result] == ["kimi-k2", "qwen-7b", "alpha"]
