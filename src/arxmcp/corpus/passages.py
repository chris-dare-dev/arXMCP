"""Passages: the one read path from the ``chunks`` table to a cited passage.

A :class:`Passage` is one stored chunk, read at one corpus version. A long
environment is stored as several chunks (``part_index`` of ``part_count``),
so a passage that a citation names may come back as several parts.

:class:`PassageReader` reads a ``chunks`` table pinned at the version its
``corpus-version.json`` marker names. It never reads the live tip: the
backfill writes new table versions without moving the marker, so the tip
and the pinned version can disagree on the same rows, and a citation is
only reproducible at a named version. :meth:`PassageReader.open` opens the
table through :func:`arxmcp.corpus.reader.open_chunks_table_with_fallback`;
the server, which already holds a handle opened that way, wraps it with the
constructor.

:meth:`PassageReader.get` fetches passages by chunk id.
:meth:`PassageReader.resolve` turns a locator into exactly one of
:class:`Found`, :class:`Ambiguous`, :class:`Moved`, :class:`Missing` or
:class:`Restricted`. It ranks nothing: candidates come back in chunk-id
order, and choosing among them is the caller's job.

Nothing here decides what the MCP tools serve. A licence never gates
serving; :class:`Restricted` is for callers that hand passage text on,
such as an export, and only :meth:`PassageReader.resolve` reports it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from arxmcp.corpus.chunk import normalized_text_hash
from arxmcp.corpus.documents_store import (
    LICENSE_STATUS_NOT_ALLOWLISTED_OPEN,
    LICENSE_STATUS_UNKNOWN,
)
from arxmcp.corpus.identifiers import is_valid_chunk_id, paper_id_from_chunk_id
from arxmcp.corpus.reader import (
    DegradedState,
    open_chunks_table_with_fallback,
    read_corpus_version,
)

#: ``Passage.revision`` for a row whose work revision is not recorded.
UNKNOWN_REVISION: Final[str] = "unknown"

#: The licence statuses whose passages :meth:`PassageReader.resolve`
#: withholds as :class:`Restricted`. The default withholds a recorded
#: licence that is not CC-allowlisted (arXiv's default
#: ``nonexclusive-distrib`` among them). It does not withhold
#: ``unknown``, which is what every row without a registry match carries,
#: books included: whether those should count too is not decided, and this
#: is the one place to change when it is.
RESTRICTED_LICENSE_STATUSES: Final[frozenset[str]] = frozenset(
    {LICENSE_STATUS_NOT_ALLOWLISTED_OPEN}
)

#: The stored columns a :class:`Passage` is read from. Only these are
#: converted out of Arrow: a row also carries three 1024-float vector
#: columns, which no passage reads.
PASSAGE_COLUMNS: Final[frozenset[str]] = frozenset({
    "chunk_id", "paper_id", "kind", "body_text", "section_path",
    "theorem_label", "theorem_name", "printed_number", "part_index",
    "part_count", "page_start", "page_end", "source_kind",
    "source_revision_id", "source_span", "license", "license_ref",
    "chunker_version", "embedder_version", "preamble_ref", "truncated",
})

_PROOF_KIND: Final[str] = "proof"
_TEXT_HASH_RE: Final = re.compile(r"[0-9a-f]{64}")

#: Columns of a work summary, the only ones its scan reads (the vector
#: columns are ~14 KB a row).
_SUMMARY_COLUMNS: Final[list[str]] = [
    "section_path",
    "chunker_version",
    "embedder_version",
]


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """The parsed ``source_span`` column: where a chunk came from.

    ``text_hash`` (``txt``) is the key a citation resolves by;
    ``parse_digest`` (``rev``) names the parse the chunk was cut from;
    ``element_id`` (``id``) is the source element's HTML id, or ``None``
    where the writer did not record one.
    """

    parse_digest: str
    text_hash: str
    element_id: str | None

    @classmethod
    def parse(cls, raw: str | None) -> SourceSpan | None:
        """The span stored as ``raw``, or ``None`` if none is recorded.

        A value that is not the documented JSON object counts as not
        recorded rather than raising: the column is filled by a backfill
        that abstains row by row, and one bad row must not fail a read.
        """
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        rev, txt, eid = obj.get("rev"), obj.get("txt"), obj.get("id")
        if not (isinstance(rev, str) and rev and isinstance(txt, str) and txt):
            return None
        return cls(rev, txt, eid if isinstance(eid, str) and eid else None)


@dataclass(frozen=True, slots=True)
class Passage:
    """One stored chunk, as read at ``corpus_version``.

    The fields hold the stored values unchanged, so a caller that echoes a
    column (the MCP tools do) sends what is stored. The properties give the
    readings a citation needs: :attr:`revision`, :attr:`parse_digest`,
    :attr:`text_hash`, :attr:`license_status` and :attr:`part`.

    ``work`` is the ``paper_id``: an arXiv id, or ``textbook:<slug>`` for a
    book. ``label`` is the ``theorem_label`` and ``name`` the
    ``theorem_name``. ``corpus_version`` is ``None`` only when the reader
    was handed a pinned table without its version.
    """

    chunk_id: str
    work: str
    kind: str
    text: str
    corpus_version: int | None
    section_path: tuple[str, ...] = ()
    label: str | None = None
    name: str | None = None
    printed_number: str | None = None
    part_index: int | None = None
    part_count: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    source_kind: str | None = None
    source_revision_id: str | None = None
    source_span: str | None = None
    license: str | None = None
    license_ref: str | None = None
    chunker_version: str | None = None
    embedder_version: str | None = None
    preamble_ref: str | None = None
    truncated: bool | None = None

    @classmethod
    def from_row(
        cls, row: Mapping[str, Any], *, corpus_version: int | None
    ) -> Passage:
        """Read one ``chunks`` row. Columns a table lacks read as ``None``:
        older notebooks predate the source-truth and part columns."""
        return cls(
            chunk_id=row["chunk_id"],
            work=row.get("paper_id"),
            kind=row.get("kind"),
            text=row.get("body_text") or "",
            corpus_version=corpus_version,
            section_path=tuple(row.get("section_path") or ()),
            label=row.get("theorem_label"),
            name=row.get("theorem_name"),
            printed_number=row.get("printed_number"),
            part_index=row.get("part_index"),
            part_count=row.get("part_count"),
            page_start=row.get("page_start"),
            page_end=row.get("page_end"),
            source_kind=row.get("source_kind"),
            source_revision_id=row.get("source_revision_id"),
            source_span=row.get("source_span"),
            license=row.get("license"),
            license_ref=row.get("license_ref"),
            chunker_version=row.get("chunker_version"),
            embedder_version=row.get("embedder_version"),
            preamble_ref=row.get("preamble_ref"),
            truncated=row.get("truncated"),
        )

    @property
    def revision(self) -> str:
        """The work revision (``<work>@vN``, or the bare work id when the
        source is unversioned), or :data:`UNKNOWN_REVISION`."""
        return self.source_revision_id or UNKNOWN_REVISION

    @property
    def span(self) -> SourceSpan | None:
        return SourceSpan.parse(self.source_span)

    @property
    def parse_digest(self) -> str | None:
        span = self.span
        return span.parse_digest if span is not None else None

    @property
    def element_id(self) -> str | None:
        span = self.span
        return span.element_id if span is not None else None

    @property
    def text_hash(self) -> str:
        """``sha256(NFC(whitespace-collapsed text))``, the ``txt`` key of
        ``source_span``. Computed from the text, so a row the backfill has
        not reached has one too; where both exist they are equal."""
        return normalized_text_hash(self.text)

    @property
    def license_status(self) -> str:
        """``eligible``, ``not-allowlisted-open`` or ``unknown``: the
        registry's decision for the work's revision, ``unknown`` when no
        registry row matched."""
        return self.license_ref or LICENSE_STATUS_UNKNOWN

    @property
    def part(self) -> tuple[int, int]:
        """``(i, n)``: part ``i`` of ``n``, 1-based. A row written before
        parts were recorded is part 1 of 1."""
        return (self.part_index or 1, self.part_count or 1)


@dataclass(frozen=True, slots=True)
class WorkSummary:
    """What the chunks table says about one work as a whole."""

    work: str
    chunk_count: int
    section_count: int
    chunker_version: str | None
    embedder_version: str | None


# ---------------------------------------------------------------------------
# Locators
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChunkLocator:
    chunk_id: str


@dataclass(frozen=True, slots=True)
class NumberLocator:
    """A numbered statement: ``Proposition 8.1`` of ``math/0212237`` is
    ``NumberLocator("math/0212237", "8.1", kind="proposition")``. Without
    ``kind`` it names any statement of that number; proofs, which carry
    their statement's number, are never matched without ``kind="proof"``."""

    work: str
    printed_number: str
    kind: str | None = None


@dataclass(frozen=True, slots=True)
class ElementLocator:
    """The chunk cut from the HTML element with id ``element_id``."""

    work: str
    element_id: str


@dataclass(frozen=True, slots=True)
class PageLocator:
    """A passage of ``kind`` on page ``page`` of a book (``textbook:<slug>``):
    one whose page range includes the page."""

    book: str
    page: int
    kind: str


@dataclass(frozen=True, slots=True)
class TextHashLocator:
    """The passage whose :attr:`Passage.text_hash` is ``text_hash``.
    Without ``work`` the whole table is scanned."""

    text_hash: str
    work: str | None = None


Locator = ChunkLocator | NumberLocator | ElementLocator | PageLocator | TextHashLocator


@dataclass(frozen=True, slots=True)
class Anchor:
    """What a citation recorded about its passage when it was taken.

    With an anchor, :meth:`PassageReader.resolve` checks that the passage
    the locator names still has the cited text, and when it does not, looks
    for that text elsewhere in the work.
    """

    text_hash: str
    parse_digest: str | None = None


# ---------------------------------------------------------------------------
# Resolutions
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candidate:
    """One of several passages a locator could mean, without its text."""

    chunk_ids: tuple[str, ...]
    work: str
    kind: str
    printed_number: str | None
    label: str | None
    section_path: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Found:
    """The locator names one passage; ``passages`` are its parts, in order."""

    passages: tuple[Passage, ...]


@dataclass(frozen=True, slots=True)
class Moved:
    """The cited text is in the corpus, but not where, or not in the parse,
    the citation recorded. ``passages`` are where it is now."""

    passages: tuple[Passage, ...]
    cited_parse_digest: str | None
    parse_digest: str | None


@dataclass(frozen=True, slots=True)
class Ambiguous:
    """The locator fits more than one passage. Nothing is chosen."""

    candidates: tuple[Candidate, ...]


@dataclass(frozen=True, slots=True)
class Missing:
    """No passage at this corpus version fits the locator."""

    locator: Locator


@dataclass(frozen=True, slots=True)
class Restricted:
    """The locator names one passage, whose licence status is in the
    reader's restricted set. Its text is withheld."""

    chunk_ids: tuple[str, ...]
    work: str
    license_status: str


Resolution = Found | Moved | Ambiguous | Missing | Restricted


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


class PassageReader:
    """Reads passages from one ``chunks`` table pinned at one version.

    ``table`` must already be pinned; :meth:`open` is the way to get one
    from a dataset path. The reader holds no cache, so two readers over one
    handle agree.
    """

    def __init__(
        self,
        table: Any,
        *,
        corpus_version: int | None,
        degraded: DegradedState | None = None,
        restricted_license_statuses: frozenset[str] = RESTRICTED_LICENSE_STATUSES,
    ) -> None:
        self._table = table
        self._corpus_version = corpus_version
        self._degraded = degraded
        self._restricted = frozenset(restricted_license_statuses)

    @classmethod
    def open(
        cls,
        lancedb_path: str | Path,
        *,
        restricted_license_statuses: frozenset[str] = RESTRICTED_LICENSE_STATUSES,
    ) -> PassageReader:
        """Open the dataset at ``lancedb_path`` at its marker's version.

        A dataset without a ``corpus-version.json`` marker is refused
        rather than read at its tip. If the marker's version is unreadable
        and the previous one opens, the reader reads that one, says so in
        :attr:`degraded`, and stamps its passages with it.
        """
        info = read_corpus_version(lancedb_path)
        if info is None:
            raise FileNotFoundError(
                f"no corpus-version.json under {lancedb_path}: a passage is "
                f"read only at a pinned corpus version"
            )
        table, degraded = open_chunks_table_with_fallback(
            lancedb_path, version=info.version
        )
        version = degraded.fallback_version if degraded is not None else info.version
        return cls(
            table,
            corpus_version=version,
            degraded=degraded,
            restricted_license_statuses=restricted_license_statuses,
        )

    @property
    def table(self) -> Any:
        return self._table

    @property
    def corpus_version(self) -> int | None:
        return self._corpus_version

    @property
    def degraded(self) -> DegradedState | None:
        return self._degraded

    @property
    def restricted_license_statuses(self) -> frozenset[str]:
        return self._restricted

    # -- reads ---------------------------------------------------------------

    def get(
        self, chunk_ids: Sequence[str], *, columns: Sequence[str] | None = None
    ) -> dict[str, Passage]:
        """The passages with these ids, keyed by id, in one query. An id
        not in the table is absent from the result.

        ``columns`` limits the read to those columns (``chunk_id`` is always
        read), for a caller that needs a few fields of many rows and not
        the vector columns; the other fields of its passages are ``None``,
        so it must not read them.
        """
        if not chunk_ids:
            return {}
        query = self._table.search().where(
            f"chunk_id IN ({_quoted_list(chunk_ids)})", prefilter=True
        )
        if columns is not None:
            query = query.select(["chunk_id", *(c for c in columns if c != "chunk_id")])
        arrow = query.limit(len(chunk_ids)).to_arrow()
        return {p.chunk_id: p for p in self.passages(arrow)}

    def passages(self, arrow: Any) -> list[Passage]:
        """Read an Arrow result of this table (such as a vector search's)
        as passages, in row order. Rows without a chunk id are skipped."""
        return [
            Passage.from_row(row, corpus_version=self._corpus_version)
            for row in arrow_rows(arrow, PASSAGE_COLUMNS)
            if row.get("chunk_id") is not None
        ]

    def summarize(self, work: str) -> WorkSummary | None:
        """Chunk count, distinct top-level sections and the chunker and
        embedder versions of ``work``, or ``None`` if it has no chunks.

        Reads every row of the work, not a capped sample, but only the
        columns the summary is made of."""
        where = f"paper_id = {_quoted(work)}"
        count = self._table.count_rows(where)
        if count == 0:
            return None
        arrow = (
            self._table.search()
            .where(where, prefilter=True)
            .select(_SUMMARY_COLUMNS)
            .limit(count)
            .to_arrow()
        )
        heads = {sp[0] for sp in arrow.column("section_path").to_pylist() if sp}
        chunkers = arrow.column("chunker_version").to_pylist()
        embedders = arrow.column("embedder_version").to_pylist()
        return WorkSummary(
            work=work,
            chunk_count=count,
            section_count=len(heads),
            chunker_version=chunkers[0] if chunkers else None,
            embedder_version=embedders[0] if embedders else None,
        )

    # -- resolution ----------------------------------------------------------

    def resolve(self, locator: Locator, *, anchor: Anchor | None = None) -> Resolution:
        """Resolve ``locator`` to exactly one outcome.

        Without ``anchor``: no passage fits is :class:`Missing`, more than
        one is :class:`Ambiguous`, one is :class:`Found` (or
        :class:`Restricted`). The parts of one long passage count as one.

        With ``anchor``, the passage must also carry the cited text. If the
        located passage has it, the answer is :class:`Found`, or
        :class:`Moved` when its stored parse digest differs from the cited
        one. If not, the cited text is looked for in the whole work: found
        once, it is :class:`Moved`; more than once, :class:`Ambiguous`;
        nowhere, :class:`Missing`.

        Raises ``ValueError`` for a malformed locator or anchor, which is
        a caller's error, not an absence.
        """
        _check_locator(locator)
        located = _group(self._locate(locator))
        if anchor is None:
            if not located:
                return Missing(locator)
            if len(located) > 1:
                return Ambiguous(tuple(_candidate(g) for g in located))
            return self._release(Found(located[0]))

        _check_text_hash(anchor.text_hash)
        cited = [g for g in located if any(p.text_hash == anchor.text_hash for p in g)]
        if len(cited) == 1:
            digest = _parse_digest(cited[0])
            if (
                anchor.parse_digest is not None
                and digest is not None
                and digest != anchor.parse_digest
            ):
                return self._release(Moved(cited[0], anchor.parse_digest, digest))
            return self._release(Found(cited[0]))
        if len(cited) > 1:
            return Ambiguous(tuple(_candidate(g) for g in cited))

        work = _work_of(locator)
        elsewhere = _group(self._by_text_hash(anchor.text_hash, work))
        if len(elsewhere) == 1:
            return self._release(
                Moved(elsewhere[0], anchor.parse_digest, _parse_digest(elsewhere[0]))
            )
        if len(elsewhere) > 1:
            return Ambiguous(tuple(_candidate(g) for g in elsewhere))
        return Missing(locator)

    def _release(self, outcome: Found | Moved) -> Found | Moved | Restricted:
        for p in outcome.passages:
            if p.license_status in self._restricted:
                return Restricted(
                    tuple(q.chunk_id for q in outcome.passages),
                    p.work,
                    p.license_status,
                )
        return outcome

    def _locate(self, locator: Locator) -> list[Passage]:
        if isinstance(locator, ChunkLocator):
            return list(self.get([locator.chunk_id]).values())
        if isinstance(locator, NumberLocator):
            kind = (
                f"kind = {_quoted(locator.kind)}"
                if locator.kind is not None
                else f"kind != {_quoted(_PROOF_KIND)}"
            )
            return self._where(
                f"paper_id = {_quoted(locator.work)} AND {kind} "
                f"AND printed_number = {_quoted(locator.printed_number)}"
            )
        if isinstance(locator, PageLocator):
            return self._where(
                f"paper_id = {_quoted(locator.book)} "
                f"AND kind = {_quoted(locator.kind)} "
                f"AND page_start <= {locator.page} AND page_end >= {locator.page}"
            )
        if isinstance(locator, ElementLocator):
            ids = self._ids_where(
                f"paper_id = {_quoted(locator.work)} AND source_span IS NOT NULL",
                ["chunk_id", "source_span"],
                lambda row: (span := SourceSpan.parse(row.get("source_span")))
                is not None
                and span.element_id == locator.element_id,
            )
            return list(self.get(ids).values())
        return self._by_text_hash(locator.text_hash, locator.work)

    def _by_text_hash(self, text_hash: str, work: str | None) -> list[Passage]:
        where = f"paper_id = {_quoted(work)}" if work is not None else None
        ids = self._ids_where(
            where,
            ["chunk_id", "body_text"],
            lambda row: normalized_text_hash(row.get("body_text") or "") == text_hash,
        )
        return list(self.get(ids).values())

    def _where(self, where: str) -> list[Passage]:
        count = self._table.count_rows(where)
        if count == 0:
            return []
        arrow = (
            self._table.search().where(where, prefilter=True).limit(count).to_arrow()
        )
        return self.passages(arrow)

    def _ids_where(
        self,
        where: str | None,
        columns: list[str],
        keep: Callable[[Mapping[str, Any]], bool],
    ) -> list[str]:
        count = (
            self._table.count_rows(where)
            if where is not None
            else self._table.count_rows()
        )
        if count == 0:
            return []
        query = self._table.search()
        if where is not None:
            query = query.where(where, prefilter=True)
        arrow = query.select(columns).limit(count).to_arrow()
        return [
            row["chunk_id"]
            for row in arrow_rows(arrow)
            if row.get("chunk_id") is not None and keep(row)
        ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def arrow_rows(
    arrow: Any, columns: Collection[str] | None = None
) -> list[dict[str, Any]]:
    """Every row of an Arrow table as a dict, column-wise then transposed,
    so a 0-row table yields ``[]``. With ``columns``, only those of them
    the table has are converted."""
    if arrow is None or arrow.num_rows == 0:
        return []
    names = [
        n for n in arrow.column_names if columns is None or n in columns
    ]
    cols = {name: arrow.column(name).to_pylist() for name in names}
    return [{name: cols[name][i] for name in names} for i in range(arrow.num_rows)]


def escape_sql_string(value: str) -> str:
    """Escape single quotes for a LanceDB SQL string literal. Applied to
    every interpolated value, including values read out of the corpus:
    labels and ids are author-controlled text."""
    return value.replace("'", "''")


def _quoted(value: str) -> str:
    return f"'{escape_sql_string(value)}'"


def _quoted_list(values: Iterable[str]) -> str:
    return ", ".join(_quoted(v) for v in values)


def _check_text_hash(text_hash: object) -> None:
    if not (isinstance(text_hash, str) and _TEXT_HASH_RE.fullmatch(text_hash)):
        raise ValueError(
            f"text hash {text_hash!r} is not 64 lowercase hex characters"
        )


def _check_text(value: object, what: str) -> None:
    if not (isinstance(value, str) and value):
        raise ValueError(f"{what} must be a non-empty string, got {value!r}")


def _check_locator(locator: object) -> None:
    if isinstance(locator, ChunkLocator):
        if not is_valid_chunk_id(locator.chunk_id):
            raise ValueError(f"chunk id {locator.chunk_id!r} is malformed")
    elif isinstance(locator, NumberLocator):
        _check_text(locator.work, "work")
        _check_text(locator.printed_number, "printed number")
        if locator.kind is not None:
            _check_text(locator.kind, "kind")
    elif isinstance(locator, ElementLocator):
        _check_text(locator.work, "work")
        _check_text(locator.element_id, "element id")
    elif isinstance(locator, PageLocator):
        _check_text(locator.book, "book")
        _check_text(locator.kind, "kind")
        page = locator.page
        if isinstance(page, bool) or not isinstance(page, int) or page < 0:
            raise ValueError(f"page must be a non-negative int, got {page!r}")
    elif isinstance(locator, TextHashLocator):
        _check_text_hash(locator.text_hash)
        if locator.work is not None:
            _check_text(locator.work, "work")
    else:
        raise ValueError(f"not a locator: {locator!r}")


def _work_of(locator: Locator) -> str | None:
    if isinstance(locator, ChunkLocator):
        return paper_id_from_chunk_id(locator.chunk_id)
    if isinstance(locator, PageLocator):
        return locator.book
    return locator.work


def _group(passages: Iterable[Passage]) -> list[tuple[Passage, ...]]:
    """Group the parts of one long passage; everything else stands alone.

    Rows are parts of one passage when they agree on work, kind, label,
    number, section and part count and no part index repeats. Two long
    statements that agree on all of that (unnumbered, unlabelled, one
    section) cannot be told apart, so their parts stay separate and the
    caller sees an ambiguity rather than a merged passage.
    """
    groups: list[tuple[Passage, ...]] = []
    parts_of: dict[tuple[Any, ...], list[Passage]] = {}
    for p in passages:
        _index, count = p.part
        if count <= 1:
            groups.append((p,))
            continue
        key = (p.work, p.kind, p.label, p.printed_number, p.section_path, count)
        parts_of.setdefault(key, []).append(p)
    for parts in parts_of.values():
        indices = [p.part[0] for p in parts]
        if len(set(indices)) == len(indices):
            groups.append(tuple(sorted(parts, key=lambda p: p.part[0])))
        else:
            groups.extend((p,) for p in parts)
    groups.sort(key=lambda g: min(p.chunk_id for p in g))
    return groups


def _parse_digest(parts: tuple[Passage, ...]) -> str | None:
    digests = {p.parse_digest for p in parts} - {None}
    return digests.pop() if len(digests) == 1 else None


def _candidate(parts: tuple[Passage, ...]) -> Candidate:
    first = parts[0]
    return Candidate(
        chunk_ids=tuple(p.chunk_id for p in parts),
        work=first.work,
        kind=first.kind,
        printed_number=first.printed_number,
        label=first.label,
        section_path=first.section_path,
    )


__all__ = [
    "PASSAGE_COLUMNS",
    "RESTRICTED_LICENSE_STATUSES",
    "UNKNOWN_REVISION",
    "Ambiguous",
    "Anchor",
    "Candidate",
    "ChunkLocator",
    "ElementLocator",
    "Found",
    "Locator",
    "Missing",
    "Moved",
    "NumberLocator",
    "PageLocator",
    "Passage",
    "PassageReader",
    "Resolution",
    "Restricted",
    "SourceSpan",
    "TextHashLocator",
    "WorkSummary",
    "arrow_rows",
    "escape_sql_string",
]
