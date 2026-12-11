"""The passage reader: one pinned read path from the chunks table to a cited
passage, and the five outcomes a locator resolves to.

Every table here is a real LanceDB table built in ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest

from arxmcp.corpus import (
    RESTRICTED_LICENSE_STATUSES,
    UNKNOWN_REVISION,
    Ambiguous,
    Anchor,
    ChunkLocator,
    ElementLocator,
    Found,
    Missing,
    Moved,
    NumberLocator,
    PageLocator,
    Passage,
    PassageReader,
    Restricted,
    TextHashLocator,
    arrow_rows,
    compute_chunk_id,
    compute_textbook_chunk_id,
    normalized_text_hash,
)
from arxmcp.corpus.schema import CHUNKS_SCHEMA_V1
from arxmcp.corpus.store import write_corpus_version_marker
from tests._graph_helpers import build_synthetic_lancedb

BRIDGELAND = "math/0212237"
BRIDGELAND_2 = "math/0307164"
BOOK = "textbook:bay11"


def _span(rev: str, body: str, element_id: str = "") -> str:
    """A source_span as the chunks backfill writes it."""
    from arxmcp.tools.notebook_chunks_backfill import _source_span_json

    return _source_span_json(rev, body, element_id)


def _arxiv(paper: str, body: str, **cols: Any) -> dict[str, Any]:
    return {
        "chunk_id": compute_chunk_id(paper, body),
        "paper_id": paper,
        "body_text": body,
        "source_kind": "arxiv",
        "license": "arxiv-license",
        **cols,
    }


def _book(page_start: int, page_end: int, body: str, **cols: Any) -> dict[str, Any]:
    return {
        "chunk_id": compute_textbook_chunk_id("bay11", f"p{page_start}", body),
        "paper_id": BOOK,
        "body_text": body,
        "source_kind": "textbook",
        "page_start": page_start,
        "page_end": page_end,
        **cols,
    }


def _reader(tmp_path: Path, rows: list[dict[str, Any]], **kw: Any) -> PassageReader:
    path = build_synthetic_lancedb(tmp_path / "lancedb", rows)
    table = lancedb.connect(str(path)).open_table("chunks")
    return PassageReader(table, corpus_version=7, **kw)


PROP_8_1 = _arxiv(
    BRIDGELAND, "Proposition 8.1. The map Z is a local homeomorphism.",
    kind="proposition", printed_number="8.1", theorem_label="S8.Thmproposition1",
    section_path=["8 Deformations"],
)
LEMMA_8_1 = _arxiv(
    BRIDGELAND_2, "Lemma 8.1. Every stability condition is locally finite.",
    kind="lemma", printed_number="8.1", section_path=["8"],
)
PROOF_8_1 = _arxiv(
    BRIDGELAND, "Proof. Follows from Theorem 7.1.",
    kind="proof", printed_number="8.1", theorem_label="S8.Thmproposition1",
    section_path=["8 Deformations"],
)


# ---------------------------------------------------------------------------
# get and the Passage record
# ---------------------------------------------------------------------------


class TestGet:
    def test_reads_passages_by_id_and_omits_absent_ones(self, tmp_path: Path) -> None:
        reader = _reader(tmp_path, [PROP_8_1, LEMMA_8_1])
        absent = compute_chunk_id(BRIDGELAND, "not stored")
        got = reader.get([PROP_8_1["chunk_id"], absent])

        assert list(got) == [PROP_8_1["chunk_id"]]
        p = got[PROP_8_1["chunk_id"]]
        assert p.work == BRIDGELAND
        assert p.kind == "proposition"
        assert p.printed_number == "8.1"
        assert p.label == "S8.Thmproposition1"
        assert p.section_path == ("8 Deformations",)
        assert p.text == PROP_8_1["body_text"]
        assert p.corpus_version == 7

    def test_no_ids_reads_nothing(self, tmp_path: Path) -> None:
        assert _reader(tmp_path, [PROP_8_1]).get([]) == {}

    def test_a_projected_read_fills_only_the_columns_asked_for(
        self, tmp_path: Path
    ) -> None:
        row = {**PROP_8_1, "license_ref": "eligible"}
        got = _reader(tmp_path, [row]).get([row["chunk_id"]], columns=["body_text"])
        p = got[row["chunk_id"]]
        assert p.text == row["body_text"]
        assert p.printed_number is None  # not read
        assert p.license_ref is None  # not read

    def test_rows_convert_only_the_named_columns(self) -> None:
        arrow = pa.table({"chunk_id": ["c"], "body_text": ["t"], "vec": [[0.5] * 4]})
        assert arrow_rows(arrow, {"chunk_id", "body_text", "absent"}) == [
            {"chunk_id": "c", "body_text": "t"}
        ]
        assert arrow_rows(arrow)[0]["vec"] == [0.5] * 4


class TestPassageReadings:
    def test_an_unbackfilled_row_reads_as_unknown(self, tmp_path: Path) -> None:
        p = _reader(tmp_path, [PROP_8_1]).get([PROP_8_1["chunk_id"]])[PROP_8_1["chunk_id"]]
        assert p.revision == UNKNOWN_REVISION
        assert p.parse_digest is None
        assert p.license_status == "unknown"
        assert p.part == (1, 1)

    def test_a_backfilled_row_reads_its_provenance(self, tmp_path: Path) -> None:
        body = PROP_8_1["body_text"]
        row = {
            **PROP_8_1,
            "source_revision_id": f"{BRIDGELAND}@v3",
            "source_span": _span("9e729a0b1c2d3e4f", body, "S8.Thmproposition1"),
            "license_ref": "eligible",
            "part_index": 2,
            "part_count": 3,
        }
        p = _reader(tmp_path, [row]).get([row["chunk_id"]])[row["chunk_id"]]
        assert p.revision == f"{BRIDGELAND}@v3"
        assert p.parse_digest == "9e729a0b1c2d3e4f"
        assert p.element_id == "S8.Thmproposition1"
        assert p.license_status == "eligible"
        assert p.part == (2, 3)

    def test_text_hash_is_the_key_the_backfill_writes(self) -> None:
        body = "Let  X be\na K3 surface.́"
        written = json.loads(_span("abcd", body))["txt"]
        p = Passage(chunk_id="c", work="w", kind="stmt", text=body, corpus_version=1)
        assert p.text_hash == written == normalized_text_hash(body)

    def test_a_malformed_span_reads_as_not_recorded(self) -> None:
        p = Passage(
            chunk_id="c", work="w", kind="stmt", text="t", corpus_version=1,
            source_span="{not json",
        )
        assert p.span is None
        assert p.parse_digest is None

    def test_a_table_without_the_newer_columns_still_reads(self) -> None:
        old = pa.table({
            "chunk_id": ["c"], "paper_id": ["w"], "kind": ["stmt"],
            "body_text": ["t"], "section_path": [["S"]],
        })
        reader = PassageReader(None, corpus_version=1)
        (p,) = reader.passages(old)
        assert p.printed_number is None
        assert p.source_span is None
        assert p.part == (1, 1)


class TestSummarize:
    def test_counts_chunks_and_top_level_sections(self, tmp_path: Path) -> None:
        rows = [
            _arxiv(BRIDGELAND, f"body {i}", kind="stmt", section_path=[s, "sub"],
                   chunker_version="v1.3", embedder_version="bge")
            for i, s in enumerate(["1 Intro", "8 Deformations", "8 Deformations"])
        ]
        summary = _reader(tmp_path, [*rows, LEMMA_8_1]).summarize(BRIDGELAND)
        assert summary is not None
        assert summary.chunk_count == 3
        assert summary.section_count == 2
        assert summary.chunker_version == "v1.3"
        assert summary.embedder_version == "bge"

    def test_an_absent_work_has_no_summary(self, tmp_path: Path) -> None:
        assert _reader(tmp_path, [PROP_8_1]).summarize("2401.99999") is None


# ---------------------------------------------------------------------------
# Opening at the marker's version
# ---------------------------------------------------------------------------


def _marker(path: Path, version: int) -> None:
    write_corpus_version_marker(
        path, version=version, chunker_version="v1.3", embedder_version="bge",
        paper_count=1, chunk_count=1,
    )


class TestOpen:
    def test_reads_the_pinned_version_not_the_tip(self, tmp_path: Path) -> None:
        path = build_synthetic_lancedb(tmp_path / "lancedb", [PROP_8_1])
        _marker(path, 1)
        # A later write that does not move the marker, as the backfill's do.
        table = lancedb.connect(str(path)).open_table("chunks")
        table.merge_insert("chunk_id").when_matched_update_all().execute(
            pa.Table.from_pylist(
                [{**_full_row(PROP_8_1), "printed_number": "8.2"}],
                schema=CHUNKS_SCHEMA_V1,
            )
        )
        assert table.version > 1

        reader = PassageReader.open(path)
        p = reader.get([PROP_8_1["chunk_id"]])[PROP_8_1["chunk_id"]]
        assert reader.corpus_version == 1
        assert p.corpus_version == 1
        assert p.printed_number == "8.1"
        assert reader.degraded is None

    def test_a_dataset_without_a_marker_is_refused(self, tmp_path: Path) -> None:
        path = build_synthetic_lancedb(tmp_path / "lancedb", [PROP_8_1])
        with pytest.raises(FileNotFoundError, match="pinned corpus version"):
            PassageReader.open(path)


def _full_row(row: dict[str, Any]) -> dict[str, Any]:
    full = {f.name: None for f in CHUNKS_SCHEMA_V1}
    full.update({
        "section_path": [], "body_tokens": "", "chunker_version": "test",
        "embedder_version": "test",
    })
    full.update(row)
    return full


# ---------------------------------------------------------------------------
# resolve without an anchor
# ---------------------------------------------------------------------------


class TestResolveByChunkId:
    def test_found(self, tmp_path: Path) -> None:
        out = _reader(tmp_path, [PROP_8_1]).resolve(ChunkLocator(PROP_8_1["chunk_id"]))
        assert isinstance(out, Found)
        assert [p.chunk_id for p in out.passages] == [PROP_8_1["chunk_id"]]

    def test_missing(self, tmp_path: Path) -> None:
        locator = ChunkLocator(compute_chunk_id(BRIDGELAND, "gone"))
        assert _reader(tmp_path, [PROP_8_1]).resolve(locator) == Missing(locator)

    def test_a_malformed_id_is_an_error_not_an_absence(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="malformed"):
            _reader(tmp_path, [PROP_8_1]).resolve(ChunkLocator("arxiv:x' OR 1=1"))


class TestResolveByNumber:
    def test_the_worked_example(self, tmp_path: Path) -> None:
        """Proposition 8.1 of math/0212237 is one row; math/0307164's 8.1 is
        a lemma, and the proposition's proof carries the same number."""
        reader = _reader(tmp_path, [PROP_8_1, LEMMA_8_1, PROOF_8_1])
        out = reader.resolve(NumberLocator(BRIDGELAND, "8.1", kind="proposition"))
        assert isinstance(out, Found)
        assert [p.chunk_id for p in out.passages] == [PROP_8_1["chunk_id"]]

        without_kind = reader.resolve(NumberLocator(BRIDGELAND, "8.1"))
        assert isinstance(without_kind, Found)
        assert without_kind.passages[0].kind == "proposition"

        proof = reader.resolve(NumberLocator(BRIDGELAND, "8.1", kind="proof"))
        assert isinstance(proof, Found)
        assert proof.passages[0].chunk_id == PROOF_8_1["chunk_id"]

    def test_one_number_on_several_statements_is_ambiguous(self, tmp_path: Path) -> None:
        """0811.2435 numbers a remark, an example and a definition "1"."""
        rows = [
            _arxiv("0811.2435", f"{kind} 1 body", kind=kind, printed_number="1")
            for kind in ("remark", "example", "definition")
        ]
        out = _reader(tmp_path, rows).resolve(NumberLocator("0811.2435", "1"))
        assert isinstance(out, Ambiguous)
        assert sorted(c.kind for c in out.candidates) == [
            "definition", "example", "remark",
        ]
        # Ranks nothing: candidates are in chunk-id order.
        ids = [c.chunk_ids[0] for c in out.candidates]
        assert ids == sorted(ids)

        remark = _reader(tmp_path / "again", rows).resolve(
            NumberLocator("0811.2435", "1", kind="remark")
        )
        assert isinstance(remark, Found)

    def test_the_parts_of_one_long_statement_are_one_passage(self, tmp_path: Path) -> None:
        parts = [
            _arxiv(BRIDGELAND, f"Theorem 9.1 part {i}", kind="stmt", printed_number="9.1",
                   theorem_label="S9.Thm1", section_path=["9"], part_index=i,
                   part_count=2)
            for i in (2, 1)
        ]
        out = _reader(tmp_path, parts).resolve(NumberLocator(BRIDGELAND, "9.1"))
        assert isinstance(out, Found)
        assert [p.part for p in out.passages] == [(1, 2), (2, 2)]

    def test_two_long_statements_alike_in_every_column_stay_apart(
        self, tmp_path: Path
    ) -> None:
        rows = [
            _arxiv(BRIDGELAND, f"statement {s} part {i}", kind="stmt",
                   printed_number="9.1", section_path=["9"], part_index=i,
                   part_count=2)
            for s in "ab" for i in (1, 2)
        ]
        out = _reader(tmp_path, rows).resolve(NumberLocator(BRIDGELAND, "9.1"))
        assert isinstance(out, Ambiguous)
        assert len(out.candidates) == 4

    def test_quotes_in_a_locator_are_escaped(self, tmp_path: Path) -> None:
        row = _arxiv(BRIDGELAND, "x", kind="stmt", printed_number="O'1")
        out = _reader(tmp_path, [row]).resolve(NumberLocator(BRIDGELAND, "O'1"))
        assert isinstance(out, Found)


class TestResolveByPage:
    def test_a_passage_whose_page_range_holds_the_page(self, tmp_path: Path) -> None:
        rows = [
            _book(22, 24, "Theorem across pages", kind="theorem"),
            _book(23, 23, "Proof on page 23", kind="proof"),
            _book(30, 30, "Theorem later", kind="theorem"),
        ]
        out = _reader(tmp_path, rows).resolve(PageLocator(BOOK, 23, "theorem"))
        assert isinstance(out, Found)
        assert out.passages[0].text == "Theorem across pages"

    def test_two_passages_of_a_kind_on_one_page_are_ambiguous(self, tmp_path: Path) -> None:
        rows = [_book(5, 5, f"Lemma {i}", kind="lemma") for i in range(2)]
        out = _reader(tmp_path, rows).resolve(PageLocator(BOOK, 5, "lemma"))
        assert isinstance(out, Ambiguous)

    def test_a_page_outside_every_range_is_missing(self, tmp_path: Path) -> None:
        rows = [_book(5, 5, "Lemma", kind="lemma"), PROP_8_1]
        locator = PageLocator(BOOK, 6, "lemma")
        assert _reader(tmp_path, rows).resolve(locator) == Missing(locator)

    @pytest.mark.parametrize("page", [-1, True, "3"])
    def test_a_bad_page_is_an_error(self, tmp_path: Path, page: Any) -> None:
        with pytest.raises(ValueError, match="page"):
            _reader(tmp_path, [PROP_8_1]).resolve(PageLocator(BOOK, page, "lemma"))


class TestResolveByElementAndTextHash:
    def test_element_id_recorded_in_the_span(self, tmp_path: Path) -> None:
        row = {
            **PROP_8_1,
            "source_span": _span("aa", PROP_8_1["body_text"], "S8.Thmproposition1"),
        }
        reader = _reader(tmp_path, [row, LEMMA_8_1])
        out = reader.resolve(ElementLocator(BRIDGELAND, "S8.Thmproposition1"))
        assert isinstance(out, Found)
        assert out.passages[0].chunk_id == PROP_8_1["chunk_id"]

        locator = ElementLocator(BRIDGELAND, "S8.Thmproposition2")
        assert reader.resolve(locator) == Missing(locator)

    def test_text_hash_within_a_work_and_across_the_table(self, tmp_path: Path) -> None:
        reader = _reader(tmp_path, [PROP_8_1, LEMMA_8_1])
        h = normalized_text_hash(PROP_8_1["body_text"])
        for locator in (TextHashLocator(h, BRIDGELAND), TextHashLocator(h)):
            out = reader.resolve(locator)
            assert isinstance(out, Found)
            assert out.passages[0].chunk_id == PROP_8_1["chunk_id"]
        elsewhere = TextHashLocator(h, BRIDGELAND_2)
        assert reader.resolve(elsewhere) == Missing(elsewhere)

    def test_the_same_text_in_two_works_is_ambiguous(self, tmp_path: Path) -> None:
        text = "Proof. Obvious."
        rows = [_arxiv(BRIDGELAND, text, kind="proof"), _arxiv(BRIDGELAND_2, text, kind="proof")]
        out = _reader(tmp_path, rows).resolve(TextHashLocator(normalized_text_hash(text)))
        assert isinstance(out, Ambiguous)
        assert {c.work for c in out.candidates} == {BRIDGELAND, BRIDGELAND_2}

    def test_a_malformed_text_hash_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="64 lowercase hex"):
            _reader(tmp_path, [PROP_8_1]).resolve(TextHashLocator("ABC"))


# ---------------------------------------------------------------------------
# Restricted
# ---------------------------------------------------------------------------


class TestRestricted:
    def test_a_work_whose_licence_is_not_open_is_withheld(self, tmp_path: Path) -> None:
        row = {**PROP_8_1, "license_ref": "not-allowlisted-open"}
        out = _reader(tmp_path, [row]).resolve(ChunkLocator(row["chunk_id"]))
        assert out == Restricted(
            (row["chunk_id"],), BRIDGELAND, "not-allowlisted-open"
        )
        assert row["body_text"] not in repr(out)

    @pytest.mark.parametrize("license_ref", [None, "unknown", "eligible"])
    def test_the_default_withholds_nothing_else(
        self, tmp_path: Path, license_ref: str | None
    ) -> None:
        row = {**PROP_8_1, "license_ref": license_ref}
        out = _reader(tmp_path, [row]).resolve(ChunkLocator(row["chunk_id"]))
        assert isinstance(out, Found)

    def test_the_restricted_set_is_one_setting(self, tmp_path: Path) -> None:
        assert frozenset({"not-allowlisted-open"}) == RESTRICTED_LICENSE_STATUSES
        row = {**PROP_8_1, "license_ref": "unknown"}
        strict = _reader(
            tmp_path, [row],
            restricted_license_statuses=frozenset({"not-allowlisted-open", "unknown"}),
        )
        assert isinstance(strict.resolve(ChunkLocator(row["chunk_id"])), Restricted)

    def test_get_never_withholds(self, tmp_path: Path) -> None:
        """Licences gate no serving decision: only resolve reports Restricted."""
        row = {**PROP_8_1, "license_ref": "not-allowlisted-open"}
        got = _reader(tmp_path, [row]).get([row["chunk_id"]])
        assert got[row["chunk_id"]].text == row["body_text"]


# ---------------------------------------------------------------------------
# resolve with an anchor: Moved
# ---------------------------------------------------------------------------


class TestAnchor:
    def _cited(self, body: str, digest: str | None) -> Anchor:
        return Anchor(normalized_text_hash(body), digest)

    def test_the_same_text_in_the_same_parse_is_found(self, tmp_path: Path) -> None:
        row = {**PROP_8_1, "source_span": _span("d1", PROP_8_1["body_text"])}
        out = _reader(tmp_path, [row]).resolve(
            NumberLocator(BRIDGELAND, "8.1", kind="proposition"),
            anchor=self._cited(PROP_8_1["body_text"], "d1"),
        )
        assert isinstance(out, Found)

    def test_the_same_text_after_a_reparse_is_moved(self, tmp_path: Path) -> None:
        row = {**PROP_8_1, "source_span": _span("d2", PROP_8_1["body_text"])}
        out = _reader(tmp_path, [row]).resolve(
            ChunkLocator(PROP_8_1["chunk_id"]),
            anchor=self._cited(PROP_8_1["body_text"], "d1"),
        )
        assert isinstance(out, Moved)
        assert (out.cited_parse_digest, out.parse_digest) == ("d1", "d2")
        assert out.passages[0].chunk_id == PROP_8_1["chunk_id"]

    def test_renumbered_text_is_found_again_by_its_hash(self, tmp_path: Path) -> None:
        """After a re-parse the cited statement is 8.2, and 8.1 now names
        another statement: the locator no longer holds the cited text."""
        cited_body = PROP_8_1["body_text"]
        moved = {**PROP_8_1, "printed_number": "8.2",
                 "source_span": _span("d2", cited_body)}
        newcomer = _arxiv(BRIDGELAND, "Proposition 8.1. A new statement.",
                          kind="proposition", printed_number="8.1",
                          source_span=_span("d2", "Proposition 8.1. A new statement."))
        reader = _reader(tmp_path, [moved, newcomer])
        locator = NumberLocator(BRIDGELAND, "8.1", kind="proposition")

        assert isinstance(reader.resolve(locator), Found)  # 8.1 still exists
        out = reader.resolve(locator, anchor=self._cited(cited_body, "d1"))
        assert isinstance(out, Moved)
        assert out.passages[0].printed_number == "8.2"
        assert (out.cited_parse_digest, out.parse_digest) == ("d1", "d2")

    def test_cited_text_that_is_gone_is_missing(self, tmp_path: Path) -> None:
        locator = NumberLocator(BRIDGELAND, "8.1", kind="proposition")
        out = _reader(tmp_path, [PROP_8_1]).resolve(
            locator, anchor=self._cited("Proposition 8.1. Old wording.", "d1")
        )
        assert out == Missing(locator)

    def test_an_anchor_picks_one_of_several_numbered_alike(self, tmp_path: Path) -> None:
        rows = [
            _arxiv("0811.2435", f"{kind} 1 body", kind=kind, printed_number="1")
            for kind in ("remark", "example")
        ]
        out = _reader(tmp_path, rows).resolve(
            NumberLocator("0811.2435", "1"), anchor=self._cited("example 1 body", None)
        )
        assert isinstance(out, Found)
        assert out.passages[0].kind == "example"

    def test_a_moved_passage_of_a_restricted_work_is_withheld(self, tmp_path: Path) -> None:
        row = {**PROP_8_1, "source_span": _span("d2", PROP_8_1["body_text"]),
               "license_ref": "not-allowlisted-open"}
        out = _reader(tmp_path, [row]).resolve(
            ChunkLocator(row["chunk_id"]),
            anchor=self._cited(PROP_8_1["body_text"], "d1"),
        )
        assert isinstance(out, Restricted)
