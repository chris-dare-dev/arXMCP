"""Proof records read from LaTeXML HTML: statement, links, citations, facts."""

from pathlib import Path

import pytest

from arxmcp.ingest.extract_proof_links import Citation, LinkTarget, extract_proof_links

FIXTURES = Path(__file__).parent / "fixtures" / "chunker"


def _block(element_id: str, heading: str, body: str = "Statement.") -> str:
    return (
        f'<div class="ltx_theorem" id="{element_id}"><h6 class="ltx_title">'
        f'<span class="ltx_tag">{heading}</span>.</h6>\n<p>{body}</p></div>\n'
    )


def _proof(body: str, heading: str = "Proof.", element_id: str = "P") -> str:
    title = f'<h6 class="ltx_title">{heading}</h6>'
    return f'<div class="ltx_proof" id="{element_id}">{title}\n<p>{body}</p></div>\n'


def _ref(target: str) -> str:
    return f'<a class="ltx_ref" href="#{target}">x</a>'


def _only(html: str):
    (record,) = extract_proof_links(html).proofs
    return record


def _proved(record) -> list[str | None]:
    return [statement.block_id for statement in record.statements]


def test_fixture_proofs_follow_their_theorems():
    html = (FIXTURES / "2307.00001" / "index.html").read_text(encoding="utf-8")
    first, second = extract_proof_links(html).proofs
    assert (first.ordinal, first.element_id, _proved(first)) == (0, None, ["myresult1"])
    assert (second.ordinal, _proved(second)) == (1, ["S1.SS1.Thmtheorem2"])
    assert first.statement_basis == second.statement_basis == "adjacent-block"
    assert (first.inside_proof, first.inside_block, first.garbled) == (False, False, False)


@pytest.mark.parametrize(("between", "basis", "gap"), [
    ("", "adjacent-block", 0),
    ("<p>We fix notation.</p>", "nearest-preceding-block", len("We fix notation.")),
    # A remark between a result and its proof is not what the proof proves.
    (_block("R2", "Remark 2", "Aside."), "nearest-preceding-block", len("Remark 2. Aside.")),
])
def test_statement_chosen_by_position(between: str, basis: str, gap: int):
    formula = '<math alttext="x^2"><mi>x</mi></math>'
    record = _only(_block("T1", "Theorem 1", formula) + between + _proof("Body."))
    assert (_proved(record), record.statement_basis, record.gap_chars) == (["T1"], basis, gap)
    assert record.statements[0].kind == "theorem-like"
    # A formula counts as its TeX source, not as its glyphs.
    assert record.statement_chars == len("Theorem 1. $x^2$")
    assert record.proof_chars == len("Proof. Body.")


def test_heading_link_outranks_the_adjacent_block():
    heading = f"Proof of Theorem {_ref('T1')}."
    record = _only(_block("T1", "Theorem 1") + _block("L2", "Lemma 2") + _proof("Body.", heading))
    assert (_proved(record), record.statement_basis) == (["T1"], "heading-link")
    assert (record.links, record.gap_chars) == ((), len("Lemma 2. Statement."))


def test_links_carry_kind_block_and_position():
    body = (
        f"By {_ref('L0')}, item {_ref('L0.i1')}, {_ref('R1')}, {_ref('S2')}, {_ref('S1.E1')},"
        f" {_ref('E9')}, {_ref('L9')}, {_ref('gone')} and <math><mtext>{_ref('T2')}</mtext></math>."
        '<table class="ltx_equation" id="E9"><tr><td>a=b</td></tr></table>'
    )
    html = (
        '<section id="S1">'
        + _block("L0", "Lemma 1.1", '<span id="L0.i1">(i)</span> Statement.')
        + _block("R1", "Remark 1.2")
        + '<table><tbody id="S1.E1"><tr><td>c=d</td></tr></tbody></table>'
        # The heading prints the number first and no word: the class names the kind.
        + _block("T2", "1.3").replace("ltx_theorem", "ltx_theorem ltx_theorem_proposition")
        + _proof(body)
        + '</section><section id="S2">' + _block("L9", "Lemma 2.1") + "</section>"
    )
    record = _only(html)
    assert _proved(record) == ["T2"]
    assert record.links == (
        LinkTarget("L0", "L0", "theorem-like", "earlier"),
        LinkTarget("L0.i1", "L0", "theorem-like", "earlier"),
        LinkTarget("R1", "R1", "remark-or-example", "earlier"),
        LinkTarget("S2", None, "section", "later"),
        LinkTarget("S1.E1", None, "equation", "earlier"),
        LinkTarget("E9", None, "equation", "inside-proof"),
        LinkTarget("L9", "L9", "theorem-like", "later"),
        LinkTarget("gone", None, "unresolved", "unresolved"),
        LinkTarget("T2", "T2", "theorem-like", "earlier"),
    )


def test_citation_keeps_keys_and_locator_and_is_not_a_link():
    cited = (
        '<cite class="ltx_cite">[<a class="ltx_ref" href="#bib.bib6">6</a>, Prop. 5.3;'
        ' <a class="ltx_ref" href="#bib.bib7">7</a>]</cite>'
    )
    record = _only(_proof(f'See {cited} and <cite class="ltx_cite">[?]</cite>.'))
    located = Citation(("bib.bib6", "bib.bib7"), ("Prop. 5.3",))
    assert record.citations == (located, Citation((), ()))
    # No block precedes this proof, so it names no statement.
    assert (record.links, record.statements, record.statement_basis) == ((), (), None)


def test_nested_proof_owns_its_links_and_reports_nesting():
    inner = _block("C1", "Claim 1") + _proof(f"Use {_ref('L0')}.", element_id="P.inner")
    outer_proof = _proof(f"Use {_ref('C1')}. {inner}", element_id="P.outer")
    outer, nested = extract_proof_links(_block("L0", "Lemma 0") + outer_proof).proofs
    assert (outer.element_id, outer.inside_proof) == ("P.outer", False)
    assert (nested.element_id, nested.inside_proof) == ("P.inner", True)
    assert outer.links == (LinkTarget("C1", "C1", "theorem-like", "inside-proof"),)
    assert (_proved(nested), nested.statement_basis) == (["C1"], "adjacent-block")
    assert nested.links == (LinkTarget("L0", "L0", "theorem-like", "earlier"),)


def test_proof_inside_its_block_and_unconverted_markup():
    garbled = '<math alttext="\\lx@xy@svg{a}"><mi>a</mi></math>'
    record = _only(_block("R1", "Remark 1", _proof(f"Then {garbled}.")))
    assert (_proved(record), record.statement_basis) == (["R1"], "nearest-preceding-block")
    assert (record.inside_block, record.gap_chars, record.garbled) == (True, None, True)
    undefined = '<span class="ltx_ERROR">\\foo</span>'
    assert _only(_block("T1", "Theorem 1", undefined) + _proof("Body.")).garbled


def test_malformed_html_gives_a_result_and_a_reason():
    truncated = _block("T1", "Theorem 1") + '<div class="ltx_proof"><p>Body <a class="ltx_ref" hre'
    assert _proved(_only("<div>" * 5000 + truncated)) == ["T1"]
    unclosed = (FIXTURES / "2307.00004" / "index.html").read_text(encoding="utf-8")
    assert _proved(_only(unclosed)) == ["S1.Thmtheorem1"]
    assert extract_proof_links("<<</div><p></i>") == extract_proof_links("")
    assert extract_proof_links(None).problems == ("parse-failed",)  # type: ignore[arg-type]
    repeated = _block("T1", "Theorem 1") + _block("T1", "Remark 2") + _proof(f"By {_ref('T1')}.")
    result = extract_proof_links(repeated)
    assert result.problems == ("duplicate-ids",)
    assert result.proofs[0].links == (LinkTarget("T1", "T1", "theorem-like", "earlier"),)
