from unittest.mock import patch, AsyncMock, MagicMock

import pytest

from app.services.web_search import _search_exa, perform_web_search, PRIMARY_DOMAINS, SECONDARY_DOMAINS


@pytest.mark.asyncio
async def test_search_exa_restricts_to_confirmed_domain_tiers():
    """Every web search triggered here is inherently a legal_rag question (web
    search never runs on conversational turns) — both confirmed domain tiers are
    passed as a hard Exa includeDomains restriction, not just the primary tier."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"results": []}

    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch('app.services.web_search.httpx.AsyncClient', return_value=mock_client):
        await _search_exa("current VAT rate", "fake-api-key", max_results=5)

    _, kwargs = mock_client.post.call_args
    sent_domains = kwargs["json"]["includeDomains"]
    for domain in PRIMARY_DOMAINS + SECONDARY_DOMAINS:
        assert domain in sent_domains


@pytest.mark.asyncio
async def test_exa_zero_results_is_not_treated_as_exa_unconfigured():
    """A domain-restricted Exa query that genuinely matches nothing must NOT fall
    through to Tavily — Tavily has no domain restriction at all, so falling through
    on an empty-but-successful Exa response would silently defeat the domain bias
    the instant it actually filters something out."""
    with patch('app.config.settings.EXA_API_KEY', 'fake-exa-key'), \
         patch('app.config.settings.TAVILY_API_KEY', 'fake-tavily-key'), \
         patch('app.services.web_search._search_exa', new=AsyncMock(return_value=[])) as mock_exa, \
         patch('app.services.web_search._search_tavily', new=AsyncMock()) as mock_tavily:
        results = await perform_web_search("current VAT rate")

    mock_exa.assert_awaited_once()
    mock_tavily.assert_not_awaited()
    assert results == []


@pytest.mark.asyncio
async def test_exa_failure_falls_through_to_tavily():
    """A None return (provider errored/misconfigured) must still fall through —
    only a genuine empty success list should short-circuit the fallback chain."""
    with patch('app.config.settings.EXA_API_KEY', 'fake-exa-key'), \
         patch('app.config.settings.TAVILY_API_KEY', 'fake-tavily-key'), \
         patch('app.services.web_search._search_exa', new=AsyncMock(return_value=None)) as mock_exa, \
         patch('app.services.web_search._search_tavily', new=AsyncMock(return_value=[
             {"title": "T", "url": "https://example.com", "content": "c"}
         ])) as mock_tavily:
        results = await perform_web_search("current VAT rate")

    mock_exa.assert_awaited_once()
    mock_tavily.assert_awaited_once()
    assert len(results) == 1
