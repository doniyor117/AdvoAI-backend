from app.routes.chat import _extract_citation_quotes, _build_citations


def test_extract_citation_quotes_strips_block_and_parses_refs():
    answer = (
        "Ish beruvchi mehnat shartnomasini bekor qilishi mumkin.\n"
        '<!--CITATIONS:[{"ref":1,"quote":"25-modda matni"},{"ref":2,"quote":"30-modda matni"}]-->'
    )
    visible, quotes = _extract_citation_quotes(answer, num_refs=2)
    assert visible == "Ish beruvchi mehnat shartnomasini bekor qilishi mumkin."
    assert quotes == {1: "25-modda matni", 2: "30-modda matni"}


def test_extract_citation_quotes_no_block_is_a_noop():
    answer = "Plain answer with no hidden block."
    visible, quotes = _extract_citation_quotes(answer, num_refs=3)
    assert visible == answer
    assert quotes == {}


def test_extract_citation_quotes_malformed_json_falls_back_safely():
    answer = "Answer text.\n<!--CITATIONS:[{not valid json}]-->"
    visible, quotes = _extract_citation_quotes(answer, num_refs=1)
    assert visible == "Answer text."
    assert quotes == {}


def test_extract_citation_quotes_out_of_range_ref_is_dropped():
    answer = 'Answer.\n<!--CITATIONS:[{"ref":1,"quote":"ok"},{"ref":9,"quote":"bad ref"}]-->'
    visible, quotes = _extract_citation_quotes(answer, num_refs=1)
    assert quotes == {1: "ok"}


def _rag_result(n):
    return {
        "parent_documents": [
            {"id": f"part-{i}", "source_doc_id": f"doc-{i}", "title": f"Part {i}", "full_markdown": "text"}
            for i in range(1, n + 1)
        ]
    }


def test_build_citations_drops_unquoted_parts_when_quotes_present():
    rag_result = _rag_result(3)
    citations = _build_citations(rag_result, is_conversational=False, ref_quotes={1: "verbatim excerpt"})
    assert len(citations) == 1
    assert citations[0]["part_id"] == "part-1"
    assert citations[0]["quote"] == "verbatim excerpt"


def test_build_citations_keeps_all_parts_when_no_quotes_parsed():
    rag_result = _rag_result(2)
    citations = _build_citations(rag_result, is_conversational=False, ref_quotes={})
    assert len(citations) == 2
    assert "quote" not in citations[0]


def test_build_citations_no_quote_fallback_restricted_to_fresh_ids():
    """Regression test: `parent_documents` here is the merged session-memory window
    (this turn's fresh matches + older parts still in the window), not just this
    turn's search. When the model's citation block is missing/unparseable, the
    fallback must NOT cite the whole merged window — only this turn's own matches
    (`fresh_ids`) are citable without an explicit quote. Otherwise a model formatting
    slip surfaces parts from turns ago that this specific answer never touched."""
    rag_result = _rag_result(3)  # part-1, part-2, part-3
    citations = _build_citations(
        rag_result, is_conversational=False, ref_quotes={}, fresh_ids={"part-2"},
    )
    assert {c["part_id"] for c in citations} == {"part-2"}
