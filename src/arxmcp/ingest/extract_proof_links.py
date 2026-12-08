"""Proof links read from one paper's LaTeXML HTML.

One record per ``ltx_proof`` block: the statement it proves and the rule
that picked it, where its links point, and the works it cites. Retrieval
reads them both ways: a proof's premises, and a statement's proof.

A record states what the markup shows. A statement picked by position is a
guess that ``statement_basis`` names, and a proof can use a result it never
links, so a missing link is no evidence that a result is unused.

The HTML is untrusted. Extraction reads no store, calls no model and does
not raise on malformed input: a link it cannot resolve is marked
``unresolved`` and a fault of the whole document is listed in ``problems``.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import takewhile
from typing import Literal

from bs4 import BeautifulSoup, ParserRejectedMarkup, Tag
from bs4.element import PageElement, PreformattedString

Kind = Literal["theorem-like", "remark-or-example", "equation", "section", "other", "unresolved"]
Position = Literal["earlier", "inside-proof", "later", "unresolved"]
Basis = Literal["heading-link", "adjacent-block", "nearest-preceding-block"]

# Heading words of the blocks a proof can belong to: the environments the
# chunker pairs with proofs.
_THEOREM_LIKE = frozenset({"theorem", "lemma", "proposition", "corollary", "claim",
                           "conjecture", "fact", "hypothesis", "observation"})
_REMARK_OR_EXAMPLE = frozenset({"remark", "remarks", "example", "examples"})
# LaTeXML numbers equations ``S2.E3``; a row of an aligned group has only such an id.
_EQUATION_ID = re.compile(r"(?:^|\.)E\d+[a-z]?$")
# A numbered result named inside a citation, as in ``[12, Prop. 5.3]``.
_LOCATOR = re.compile(
    r"\b(?:Theorem|Thm|Lemma|Lem|Proposition|Prop|Corollary|Cor)\b\.?\s*[A-Z]?\.?\d+(?:\.\d+)*",
    re.IGNORECASE,
)
# TeX internals LaTeXML leaves in a formula it could not convert.
_GARBLED = re.compile(r"\\lx@|\\resizebox|\\mathchoice|\\ignorespaces")


@dataclass(frozen=True)
class LinkTarget:
    """Where a link in a proof points, resolved inside the same paper.

    A target inside a theorem environment takes that block's kind, and
    ``block_id`` names the block. ``position`` places the target against the
    proof in document order. Both are ``unresolved`` when no element has the id.
    """

    target_id: str
    block_id: str | None
    kind: Kind
    position: Position


@dataclass(frozen=True)
class Citation:
    """A citation of another work: the ids of its bibliography entries, and as
    unmatched text the numbered results named with them ("Theorem 3.4")."""

    keys: tuple[str, ...]
    locators: tuple[str, ...]


@dataclass(frozen=True)
class ProofRecord:
    """One proof block; ``ordinal`` is its place among the paper's proofs.

    ``statements`` are the targets taken as proved. The basis is
    ``heading-link`` when the proof's heading links them ("Proof of Theorem
    2"), ``adjacent-block`` when the nearest block before the proof ends
    where the proof starts, and ``nearest-preceding-block`` when text stands
    in between or the block encloses the proof. A remark or example between
    a result and its proof is text in between, not the block that is proved.
    No statement means no block precedes the proof; several mean the heading
    links several and does not say which is proved.

    ``gap_chars`` counts the text between the proof and the nearest
    statement that ends before it, and is None when none does. Lengths count
    text with each formula as its TeX source. ``garbled`` is set when the
    proof or a statement holds markup LaTeXML failed to convert.
    """

    element_id: str | None
    ordinal: int
    statements: tuple[LinkTarget, ...]
    statement_basis: Basis | None
    links: tuple[LinkTarget, ...]
    citations: tuple[Citation, ...]
    gap_chars: int | None
    statement_chars: int
    proof_chars: int
    inside_proof: bool
    inside_block: bool
    garbled: bool


@dataclass(frozen=True)
class ProofLinks:
    """Every proof of one paper in document order, with what limits the
    result: ``parse-failed`` (nothing could be read) or ``duplicate-ids``
    (a link to a repeated id resolves to its first element)."""

    proofs: tuple[ProofRecord, ...] = ()
    problems: tuple[str, ...] = ()


class _Document:
    """The parsed paper, indexed once. Elements are keyed by ``id()``: bs4
    compares tags by content, so equal markup would otherwise share a key.
    Every lookup iterates, so deep nesting cannot exhaust the recursion limit."""

    def __init__(self, soup: Tag) -> None:
        tags = soup.find_all(True)
        self.order = {id(tag): rank for rank, tag in enumerate(tags)}
        with_id = [tag for tag in tags if tag.get("id")]
        self.by_id = {tag["id"]: tag for tag in reversed(with_id)}  # the first element wins
        self.duplicate_ids = len(self.by_id) < len(with_id)
        self.blocks = [tag for tag in with_id if "ltx_theorem" in _classes(tag)]
        self.block_order = [self.order[id(block)] for block in self.blocks]
        self.block_kind = {id(block): _block_kind(block) for block in self.blocks}
        self.proofs = [tag for tag in tags if "ltx_proof" in _classes(tag)]
        self.in_formula = {id(n) for math in soup.find_all("math") for n in math.descendants}

    def text(self, nodes: Iterable[PageElement]) -> str:
        """Text of ``nodes`` with each formula as its TeX source, as in chunk bodies."""
        parts = []
        for node in nodes:
            if id(node) in self.in_formula or isinstance(node, PreformattedString):
                continue
            if not isinstance(node, Tag):
                parts.append(str(node))
            elif node.name == "math":
                parts.append(f"${node.get('alttext') or node.get_text(' ', strip=True)}$")
        return " ".join("".join(parts).split())


def extract_proof_links(html: str) -> ProofLinks:
    """Return one record per proof block of a paper's LaTeXML HTML."""
    try:
        doc = _Document(BeautifulSoup(html, "html.parser"))
    except (ParserRejectedMarkup, RecursionError, TypeError, ValueError):
        return ProofLinks(problems=("parse-failed",))
    proofs = tuple(_record(doc, ordinal, proof) for ordinal, proof in enumerate(doc.proofs))
    return ProofLinks(proofs, ("duplicate-ids",) if doc.duplicate_ids else ())


def _record(doc: _Document, ordinal: int, proof: Tag) -> ProofRecord:
    heading = proof.find(class_="ltx_title", recursive=False)
    statements: dict[str, LinkTarget] = {}
    links: list[LinkTarget] = []
    citations: list[Citation] = []
    for node in proof.find_all(_is_reference):
        if node.find_parent(class_="ltx_proof") is not proof:
            continue  # a nested proof owns it
        if "ltx_cite" in _classes(node):
            keys = (_fragment(a) for a in node.find_all("a") if "ltx_ref" in _classes(a))
            locators = _LOCATOR.findall(" ".join(node.get_text().split()))
            citations.append(Citation(tuple(filter(None, keys)), tuple(locators)))
        elif _fragment(node) and node.find_parent(class_="ltx_cite") is None:
            target = _resolve(doc, proof, _fragment(node))
            if any(parent is heading for parent in node.parents):
                statements.setdefault(target.block_id or target.target_id, target)
            else:
                links.append(target)
    basis: Basis | None = "heading-link" if statements else None
    before = 0 if statements else bisect_left(doc.block_order, doc.order[id(proof)])
    for block in reversed(doc.blocks[:before]):
        kind = doc.block_kind[id(block)]
        if kind != "remark-or-example" or any(parent is block for parent in proof.parents):
            statements[block["id"]] = LinkTarget(block["id"], block["id"], kind, "earlier")
            break
    stated = [doc.by_id[key] for key in statements if key in doc.by_id]
    # A statement opened before the proof that does not enclose it has ended.
    ended = [
        tag for tag in stated
        if doc.order[id(tag)] < doc.order[id(proof)] and not any(p is tag for p in proof.parents)
    ]
    gap_chars = None
    if ended:
        nearest = max(ended, key=lambda tag: doc.order[id(tag)])
        own = {id(node) for node in nearest.descendants}
        after = takewhile(lambda node: node is not proof, nearest.next_elements)
        gap_chars = len(doc.text(node for node in after if id(node) not in own))
    if statements and basis is None:
        basis = "adjacent-block" if gap_chars == 0 else "nearest-preceding-block"
    texts = [doc.text(tag.descendants) for tag in (proof, *stated)]
    enclosing = {c for parent in proof.parents for c in _classes(parent)}
    return ProofRecord(
        element_id=proof.get("id") or None, ordinal=ordinal,
        statements=tuple(statements.values()), statement_basis=basis,
        links=tuple(links), citations=tuple(citations), gap_chars=gap_chars,
        statement_chars=sum(map(len, texts[1:])), proof_chars=len(texts[0]),
        inside_proof="ltx_proof" in enclosing, inside_block="ltx_theorem" in enclosing,
        garbled=any(_GARBLED.search(text) for text in texts)
        or any(tag.find(class_="ltx_ERROR") is not None for tag in (proof, *stated)),
    )


def _resolve(doc: _Document, proof: Tag, target_id: str) -> LinkTarget:
    """Classify the element a link names, as seen from ``proof``."""
    target = doc.by_id.get(target_id)
    if target is None:
        return LinkTarget(target_id, None, "unresolved", "unresolved")
    # The innermost block holding the target, unless the proof holds both.
    lineage = [target, *target.parents]
    within = takewhile(lambda node: node is not proof, lineage)
    block = next((node for node in within if id(node) in doc.block_kind), None)
    held = target if block is None else block
    block_id = None if block is None else block["id"]
    kind = _element_kind(target) if block is None else doc.block_kind[id(block)]
    if any(node is proof for node in lineage):
        return LinkTarget(target_id, block_id, kind, "inside-proof")
    earlier = doc.order[id(held)] < doc.order[id(proof)]
    return LinkTarget(target_id, block_id, kind, "earlier" if earlier else "later")


def _block_kind(block: Tag) -> Kind:
    """Classify a theorem environment by the word its heading prints. Authors
    name environments freely (``thm``, ``prp``), so the class is read last."""
    title = block.find(class_="ltx_title", recursive=False)
    tag = None if title is None else title.find(class_="ltx_tag") or title
    words = re.findall(r"[a-z]+", tag.get_text(" ").lower()) if tag is not None else []
    words += [c.removeprefix("ltx_theorem_").lower() for c in _classes(block)]
    for word in words:
        if word in _THEOREM_LIKE:
            return "theorem-like"
        if word in _REMARK_OR_EXAMPLE:
            return "remark-or-example"
    return "other"


def _element_kind(tag: Tag) -> Kind:
    by_class = any(c.startswith("ltx_eq") for c in _classes(tag))
    if by_class or _EQUATION_ID.search(tag.get("id") or ""):
        return "equation"
    return "section" if tag.name == "section" else "other"


def _classes(tag: Tag) -> list[str]:
    return tag.get("class") or []


def _is_reference(tag: Tag) -> bool:
    return "ltx_cite" in _classes(tag) or (tag.name == "a" and "ltx_ref" in _classes(tag))


def _fragment(anchor: Tag) -> str:
    """The id a same-document link names; empty for any other link."""
    href = anchor.get("href")
    return href[1:] if isinstance(href, str) and href.startswith("#") else ""
