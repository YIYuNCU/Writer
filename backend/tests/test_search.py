import json

import httpx

from test_writer import ok, setup

from app import websearch
from app.providers import Provider

DDG_HTML = """
<html><body>
<div class="result results_links">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fsong">宋代科举</a>
  </h2>
  <a class="result__snippet" href="#">科举考试分为解试、省试和殿试。</a>
</div>
<div class="result results_links">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a" href="https://example.org/exam">科举流程</a>
  </h2>
  <a class="result__snippet" href="#">考生需经过乡试与会试。</a>
</div>
</body></html>
"""


def test_ddg_parser_extracts_results():
    results = websearch.parse_ddg_html(DDG_HTML, 5)
    assert len(results) == 2
    assert results[0]["title"] == "宋代科举"
    assert results[0]["url"] == "https://example.com/song"
    assert "解试" in results[0]["snippet"]
    assert results[1]["url"] == "https://example.org/exam"


def test_search_settings_save_and_hide_keys(api, monkeypatch):
    store = {}
    monkeypatch.setattr(
        websearch.keyring,
        "set_password",
        lambda service, account, value: store.__setitem__(
            (service, account), value
        ),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "get_password",
        lambda service, account: store.get((service, account)),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "delete_password",
        lambda service, account: store.pop((service, account), None),
    )
    saved = ok(
        api.put(
            "settings/search",
            json={
                "provider": "deepseek",
                "deepseek_base_url": "https://api.deepseek.com",
                "deepseek_key": "sk-search-secret",
                "mimo_base_url": "https://api.xiaomimimo.com/v1",
                "mimo_model": "mimo-v2.5-pro",
                "mimo_key": "mimo-secret",
                "count": 4,
                "max_keyword": 2,
            },
        )
    )
    assert saved["provider"] == "deepseek"
    assert saved["count"] == 4
    assert saved["has_key"] == {"deepseek": True, "mimo": True}
    assert "sk-search-secret" not in json.dumps(saved)
    loaded = ok(api.get("settings/search"))
    assert loaded["has_key"] == {"deepseek": True, "mimo": True}
    assert "mimo-secret" not in json.dumps(loaded)
    assert store[("Writer.Search", "deepseek")] == "sk-search-secret"
    assert store[("Writer.Search", "mimo")] == "mimo-secret"
    # Clearing a key removes it from keyring and updates flags.
    cleared = ok(
        api.put(
            "settings/search",
            json={
                "provider": "deepseek",
                "deepseek_base_url": "https://api.deepseek.com",
                "clear_deepseek_key": True,
                "mimo_base_url": "https://api.xiaomimimo.com/v1",
                "mimo_model": "mimo-v2.5-pro",
                "count": 4,
                "max_keyword": 2,
            },
        )
    )
    assert cleared["has_key"] == {"deepseek": False, "mimo": True}
    assert ("Writer.Search", "deepseek") not in store
    assert api.put(
        "settings/search",
        json={
            "provider": "deepseek",
            "deepseek_base_url": "ftp://bad",
            "mimo_base_url": "https://api.xiaomimimo.com/v1",
            "mimo_model": "mimo-v2.5-pro",
        },
    ).status_code == 422


def test_search_endpoint_deepseek_mimo_ddg(api, monkeypatch):
    book, _root, _ch = setup(api)
    pid = book.split("/")[-1]
    store = {("Writer.Search", "deepseek"): "ds-key", ("Writer.Search", "mimo"): "mimo-key"}
    monkeypatch.setattr(
        websearch.keyring,
        "get_password",
        lambda service, account: store.get((service, account)),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "set_password",
        lambda service, account, value: store.__setitem__(
            (service, account), value
        ),
    )
    monkeypatch.setattr(
        websearch.keyring, "delete_password", lambda service, account: None
    )
    ok(
        api.put(
            "settings/search",
            json={
                "provider": "auto",
                "deepseek_base_url": "https://api.deepseek.com",
                "deepseek_key": "ds-key",
                "mimo_base_url": "https://api.xiaomimimo.com/v1",
                "mimo_model": "mimo-v2.5-pro",
                "mimo_key": "mimo-key",
                "count": 3,
                "max_keyword": 2,
            },
        )
    )
    calls = []

    async def upstream(self, request):
        calls.append(request)
        url = str(request.url)
        if "api.deepseek.com" in url:
            body = json.loads(request.content)
            assert body["query"] == "宋代科举"
            assert body["need_content"] is True
            assert request.headers["authorization"] == "Bearer ds-key"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "科举制度",
                            "url": "https://example.com/keju",
                            "snippet": "短摘要",
                            "summary": "长摘要",
                            "content": "详细内容",
                            "date": "2026-01-01T00:00:00Z",
                            "site_name": "百科",
                            "authority": 3,
                            "rerank_score": 2.2,
                        }
                    ]
                },
            )
        if "xiaomimimo.com" in url:
            body = json.loads(request.content)
            assert body["tools"][0]["type"] == "web_search"
            assert body["tools"][0]["force_search"] is True
            assert body["tools"][0]["max_keyword"] == 2
            assert request.headers["api-key"] == "mimo-key"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "MiMo 整理答案",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url_citation": {
                                            "title": "MiMo 来源",
                                            "url": "https://example.com/mimo",
                                            "content": "MiMo 来源内容",
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if "duckduckgo.com" in url:
            return httpx.Response(200, text=DDG_HTML)
        return httpx.Response(404, text="not found")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    deepseek = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "宋代科举", "provider": "deepseek"},
        )
    )
    assert deepseek["provider"] == "deepseek"
    result = deepseek["results"][0]
    assert result["title"] == "科举制度"
    assert result["content"] == "详细内容"
    assert result["snippet"] == "短摘要"
    assert result["source"] == "deepseek"
    assert calls[-1].url.path == "/v1/tools/search"

    mimo = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "宋代科举", "provider": "mimo"},
        )
    )
    assert mimo["provider"] == "mimo"
    urls = [r["url"] for r in mimo["results"]]
    assert "https://example.com/mimo" in urls
    assert any("MiMo 联网综合摘要" in r["title"] for r in mimo["results"])

    ddg = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "宋代科举", "provider": "ddg"},
        )
    )
    assert ddg["provider"] == "ddg"
    assert ddg["results"][0]["url"] == "https://example.com/song"
    calls_before = len(calls)
    cached = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "宋代科举", "provider": "ddg"},
        )
    )
    assert cached.get("cached") is True
    assert cached["results"][0]["url"] == "https://example.com/song"
    assert len(calls) == calls_before

    # Auto falls back to DuckDuckGo when DeepSeek fails.
    ok(
        api.put(
            "settings/search",
            json={
                "provider": "auto",
                "deepseek_base_url": "https://api.deepseek.com",
                "mimo_base_url": "https://api.xiaomimimo.com/v1",
                "mimo_model": "mimo-v2.5-pro",
                "count": 3,
                "max_keyword": 2,
            },
        )
    )
    store.clear()
    auto = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "宋代科举"},
        )
    )
    assert auto["provider"] == "ddg"


def test_search_reuses_model_profile_keys(api, monkeypatch):
    store = {}
    monkeypatch.setattr(
        websearch.keyring,
        "set_password",
        lambda service, account, value: store.__setitem__((service, account), value),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "get_password",
        lambda service, account: store.get((service, account)),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "delete_password",
        lambda service, account: store.pop((service, account), None),
    )
    book, _root, _ch = setup(api)
    pid = book.split("/")[-1]
    ds = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "普通 DeepSeek 模型",
                "protocol": "compatible",
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": "sk-model-deepseek",
            },
        )
    )
    mimo = ok(
        api.post(
            "llm/profiles",
            json={
                "name": "普通 MiMo 模型",
                "protocol": "compatible",
                "base_url": "https://api.xiaomimimo.com/v1",
                "model": "mimo-v2.5-pro",
                "api_key": "sk-model-mimo",
            },
        )
    )
    assert ds["has_key"] is True and mimo["has_key"] is True
    delivered = ok(
        api.put(
            "settings/search",
            json={
                "provider": "auto",
                "deepseek_base_url": "https://api.deepseek.com",
                "mimo_base_url": "https://api.xiaomimimo.com/v1",
                "mimo_model": "mimo-v2.5-pro",
                "count": 3,
                "max_keyword": 2,
                "clear_deepseek_key": True,
                "clear_mimo_key": True,
            },
        )
    )
    assert delivered["has_key"] == {"deepseek": False, "mimo": False}
    assert delivered["reuse"] == {"deepseek": True, "mimo": True}
    loaded = ok(api.get("settings/search"))
    assert loaded["has_key"] == {"deepseek": False, "mimo": False}
    assert loaded["reuse"] == {"deepseek": True, "mimo": True}

    calls = []

    async def upstream(self, request):
        calls.append(request)
        url = str(request.url)
        if "api.deepseek.com" in url:
            assert request.headers["authorization"] == "Bearer sk-model-deepseek"
            body = json.loads(request.content)
            assert body["query"] == "复用模型密钥"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "复用模型密钥结果",
                            "url": "https://example.com/model-key",
                            "snippet": "来自模型服务密钥",
                            "content": "复用模型密钥内容",
                        }
                    ]
                },
            )
        if "xiaomimimo.com" in url:
            assert request.headers["api-key"] == "sk-model-mimo"
            assert request.headers["authorization"] == "Bearer sk-model-mimo"
            body = json.loads(request.content)
            assert body["model"] == "mimo-v2.5-pro"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "MiMo 复用结果",
                                "annotations": [
                                    {
                                        "url_citation": {
                                            "title": "MiMo 模型密钥来源",
                                            "url": "https://example.com/mimo-key",
                                            "content": "内容",
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404, text="not found")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    deepseek = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "复用模型密钥", "provider": "deepseek"},
        )
    )
    assert deepseek["provider"] == "deepseek"
    assert deepseek["results"][0]["url"] == "https://example.com/model-key"
    assert any("api.deepseek.com" in str(r.url) for r in calls)
    assert calls[-1].headers["authorization"] == "Bearer sk-model-deepseek"
    mimo_result = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "复用模型密钥", "provider": "mimo"},
        )
    )
    assert mimo_result["provider"] == "mimo"
    assert mimo_result["results"][0]["url"] == "https://example.com/mimo-key"


def test_search_reuses_custom_deepseek_profile_key_at_profile_base(api, monkeypatch):
    store = {}
    monkeypatch.setattr(
        websearch.keyring,
        "get_password",
        lambda service, account: store.get((service, account)),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "set_password",
        lambda service, account, value: store.__setitem__((service, account), value),
    )
    monkeypatch.setattr(
        websearch.keyring,
        "delete_password",
        lambda service, account: store.pop((service, account), None),
    )
    book, _root, _ch = setup(api)
    pid = book.split("/")[-1]
    ok(
        api.post(
            "llm/profiles",
            json={
                "name": "DeepSeek 兼容入口",
                "protocol": "compatible",
                "base_url": "https://gateway.example/v1",
                "model": "deepseek-chat",
                "api_key": "sk-gateway-deepseek",
            },
        )
    )
    loaded = ok(api.get("settings/search"))
    assert loaded["reuse"]["deepseek"] is True
    calls = []

    async def upstream(self, request):
        calls.append(request)
        assert request.url.host == "gateway.example"
        assert request.url.path == "/v1/tools/search"
        assert request.headers["authorization"] == "Bearer sk-gateway-deepseek"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "兼容入口结果",
                        "url": "https://example.com/gateway",
                        "snippet": "摘要",
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    result = ok(
        api.post(
            f"projects/{pid}/research/search",
            json={"query": "测试自定义入口", "provider": "deepseek"},
        )
    )
    assert result["provider"] == "deepseek"
    assert result["results"][0]["url"] == "https://example.com/gateway"
    assert len(calls) == 1
    assert calls[0].url.host == "gateway.example"


def test_search_missing_key_error(api):
    book, _root, _ch = setup(api)
    pid = book.split("/")[-1]
    ok(
        api.put(
            "settings/search",
            json={
                "provider": "deepseek",
                "deepseek_base_url": "https://api.deepseek.com",
                "clear_deepseek_key": True,
                "mimo_base_url": "https://api.xiaomimimo.com/v1",
                "mimo_model": "mimo-v2.5-pro",
                "count": 5,
                "max_keyword": 3,
            },
        )
    )
    res = api.post(
        f"projects/{pid}/research/search",
        json={"query": "test", "provider": "deepseek"},
    )
    assert res.status_code == 502
    assert "未配置 DeepSeek" in res.json()["detail"]


def test_research_add_ai_and_direct(api, monkeypatch):
    book, _root, _ch = setup(api)
    pid = book.split("/")[-1]
    prompts = []

    async def fake(self, prompt, structured):
        prompts.append(str(prompt))
        assert "联网搜索结果" in str(prompt)
        assert "仅作事实素材" in str(prompt)
        yield (
            json.dumps(
                {
                    "title": "宋代科举流程",
                    "content": "解试、省试、殿试三级。\n来源：https://example.com/song",
                },
                ensure_ascii=False,
            ),
            {"prompt_tokens": 100, "completion_tokens": 30},
        )

    monkeypatch.setattr(Provider, "stream", fake)
    entry = ok(
        api.post(
            f"projects/{pid}/research/add",
            json={
                "query": "宋代科举",
                "kind": "term",
                "instruction": "关注考试层级",
                "sources": [
                    {
                        "title": "宋代科举",
                        "url": "https://example.com/song",
                        "snippet": "三级考试",
                        "content": "解试省试殿试",
                        "source": "ddg",
                    }
                ],
            },
        )
    )
    assert entry["kind"] == "term"
    assert entry["title"] == "宋代科举流程"
    assert entry["meta"]["research"] is True
    assert entry["meta"]["query"] == "宋代科举"
    assert entry["meta"]["sources"][0]["url"] == "https://example.com/song"
    assert prompts and "关注考试层级" in prompts[0]
    data = ok(api.get(book))
    assert any(e["id"] == entry["id"] for e in data["entries"])
    assert data["usage"][-1]["model"] == "demo"

    direct = ok(
        api.post(
            f"projects/{pid}/research/add",
            json={
                "query": "宋代科举",
                "kind": "rule",
                "direct": True,
                "sources": [
                    {
                        "title": "宋代科举",
                        "url": "https://example.com/song",
                        "snippet": "三级考试",
                        "content": "解试省试殿试",
                        "source": "ddg",
                    }
                ],
            },
        )
    )
    assert direct["kind"] == "rule"
    assert "https://example.com/song" in direct["content"]
    assert "解试省试殿试" in direct["content"]
    assert api.post(
        f"projects/{pid}/research/add",
        json={"query": "x", "kind": "bad", "sources": [{"title": "a"}]},
    ).status_code == 422
