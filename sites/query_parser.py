"""
Unified boolean query parser and compiler for all supported Booru platforms.

Supported syntax (symbol-based operators only):
  - Space: logical AND
  - |:     logical OR
  - -:     logical NOT (prefix on a single tag or on a parenthesized group, e.g. -(a | b))
  - (...): grouping parentheses (while preserving Booru tag suffixes such as character_(series))

Precedence: NOT (-) > AND (space) > OR (|)
"""

from dataclasses import dataclass
from typing import Union


MAX_DNF_CLAUSES = 32

# Known Booru meta-tag prefixes that are not plain tag names.
META_TAG_PREFIXES = (
    "rating:",
    "score:",
    "id:",
    "sort:",
    "order:",
    "width:",
    "height:",
    "type:",
    "md5:",
    "source:",
    "parent:",
    "pool:",
    "fav:",
    "status:",
    "user:",
    "date:",
)


class QuerySyntaxError(ValueError):
    """Raised when a user tag expression is syntactically invalid or unsafe."""


class UnsupportedSiteFilterError(ValueError):
    """Raised when a valid query uses filters unsupported by a target site."""

    def __init__(self, site: str, reason: str):
        self.site = site
        self.reason = reason
        super().__init__(f"{site.upper()}: {reason}")


@dataclass(frozen=True)
class Token:
    kind: str  # "LPAREN", "RPAREN", "OR", "NOT", "TAG"
    value: str = ""


@dataclass(frozen=True)
class TermNode:
    text: str
    negated: bool = False


@dataclass(frozen=True)
class NotNode:
    child: "AstNode"


@dataclass(frozen=True)
class AndNode:
    children: tuple["AstNode", ...]


@dataclass(frozen=True)
class OrNode:
    children: tuple["AstNode", ...]


AstNode = Union[TermNode, NotNode, AndNode, OrNode]


def is_meta_term(tag_text: str) -> bool:
    """Returns True if tag_text is a meta-filter (e.g. rating:explicit, score:>50)."""
    low = tag_text.lower()
    if low.startswith(META_TAG_PREFIXES):
        return True
    if low.startswith(("score>", "score<")):
        return True
    return False


def has_wildcard(tag_text: str) -> bool:
    return "*" in tag_text


def tokenize_query(query: str) -> list[Token]:
    """
    Tokenizes a tag expression while keeping Booru tag parentheses like `frieren_(sousou_no_frieren)`
    intact as part of the tag token.
    """
    tokens: list[Token] = []
    n = len(query)
    i = 0

    while i < n:
        ch = query[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "|":
            tokens.append(Token("OR", "|"))
            i += 1
            continue
        if ch == "(":
            tokens.append(Token("LPAREN", "("))
            i += 1
            continue
        if ch == ")":
            tokens.append(Token("RPAREN", ")"))
            i += 1
            continue
        if ch == "-":
            if i + 1 >= n or query[i + 1].isspace() or query[i + 1] in ("|", ")"):
                raise QuerySyntaxError("Standalone '-' must be followed by a tag or '(' group.")
            tokens.append(Token("NOT", "-"))
            i += 1
            continue

        # Read a tag token; '(' inside a tag (e.g. vanilla_(nekopara)) opens balanced tag_paren_depth
        start = i
        tag_paren_depth = 0
        while i < n:
            c = query[i]
            if c.isspace() or c == "|":
                break
            if c == "(":
                tag_paren_depth += 1
                i += 1
                continue
            if c == ")":
                if tag_paren_depth > 0:
                    tag_paren_depth -= 1
                    i += 1
                    continue
                # Grouping ')' closing an outer '(' expression
                break
            i += 1

        if tag_paren_depth > 0:
            raise QuerySyntaxError(
                f"Unclosed '(' inside tag '{query[start:i]}'. Put a space before grouping '('."
            )

        tag_val = query[start:i]
        if not tag_val:
            raise QuerySyntaxError("Empty tag token.")
        tokens.append(Token("TAG", tag_val))

    return tokens


class _Parser:
    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def consume(self) -> Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> AstNode:
        if not self.tokens:
            raise QuerySyntaxError("Query cannot be empty.")
        node = self._parse_or()
        if self.peek() is not None:
            tok = self.peek()
            raise QuerySyntaxError(f"Unexpected token '{tok.value}'.")
        return node

    def _parse_or(self) -> AstNode:
        branches = [self._parse_and()]
        while (tok := self.peek()) is not None and tok.kind == "OR":
            self.consume()
            if self.peek() is None or self.peek().kind in ("OR", "RPAREN"):
                raise QuerySyntaxError("Expected a tag or group after '|'.")
            branches.append(self._parse_and())
        return branches[0] if len(branches) == 1 else OrNode(tuple(branches))

    def _parse_and(self) -> AstNode:
        factors: list[AstNode] = []
        while (tok := self.peek()) is not None and tok.kind not in ("OR", "RPAREN"):
            factors.append(self._parse_unary())
        if not factors:
            raise QuerySyntaxError("Empty clause before '|' or ')'.")
        return factors[0] if len(factors) == 1 else AndNode(tuple(factors))

    def _parse_unary(self) -> AstNode:
        tok = self.peek()
        if tok is None:
            raise QuerySyntaxError("Unexpected end of query.")
        if tok.kind == "NOT":
            self.consume()
            nxt = self.peek()
            if nxt is None or nxt.kind in ("OR", "RPAREN", "NOT"):
                raise QuerySyntaxError("'-' must precede a tag or '(' group.")
            return NotNode(self._parse_unary())
        if tok.kind == "LPAREN":
            self.consume()
            if self.peek() is None or self.peek().kind == "RPAREN":
                raise QuerySyntaxError("Empty '()' group is not allowed.")
            inner = self._parse_or()
            closing = self.peek()
            if closing is None or closing.kind != "RPAREN":
                raise QuerySyntaxError("Missing closing ')'.")
            self.consume()
            return inner
        if tok.kind == "TAG":
            self.consume()
            return TermNode(tok.value, negated=False)
        raise QuerySyntaxError(f"Unexpected '{tok.value}'.")


def _to_nnf(node: AstNode) -> AstNode:
    """Pushes negations down to leaves via De Morgan's laws."""
    if isinstance(node, TermNode):
        return node
    if isinstance(node, NotNode):
        child = node.child
        if isinstance(child, TermNode):
            return TermNode(child.text, negated=not child.negated)
        if isinstance(child, NotNode):
            return _to_nnf(child.child)
        if isinstance(child, AndNode):
            return OrNode(tuple(_to_nnf(NotNode(c)) for c in child.children))
        if isinstance(child, OrNode):
            return AndNode(tuple(_to_nnf(NotNode(c)) for c in child.children))
    if isinstance(node, AndNode):
        return AndNode(tuple(_to_nnf(c) for c in node.children))
    if isinstance(node, OrNode):
        return OrNode(tuple(_to_nnf(c) for c in node.children))
    raise QuerySyntaxError("Unsupported AST node.")


def _expand_dnf(node: AstNode) -> list[list[TermNode]]:
    """Expands an NNF AST into Disjunctive Normal Form (list of AND-clauses)."""
    if isinstance(node, TermNode):
        return [[node]]
    if isinstance(node, OrNode):
        clauses: list[list[TermNode]] = []
        for child in node.children:
            clauses.extend(_expand_dnf(child))
            if len(clauses) > MAX_DNF_CLAUSES:
                raise QuerySyntaxError(f"Query expands to too many OR branches (max {MAX_DNF_CLAUSES}).")
        return clauses
    if isinstance(node, AndNode):
        acc: list[list[TermNode]] = [[]]
        for child in node.children:
            child_clauses = _expand_dnf(child)
            next_acc: list[list[TermNode]] = []
            for left in acc:
                for right in child_clauses:
                    next_acc.append(left + right)
                    if len(next_acc) > MAX_DNF_CLAUSES:
                        raise QuerySyntaxError(
                            f"Query expands to too many OR branches (max {MAX_DNF_CLAUSES})."
                        )
            acc = next_acc
        return acc
    raise QuerySyntaxError("Unexpected AST node during DNF expansion.")


def _simplify_and_validate_clauses(raw_clauses: list[list[TermNode]]) -> list[list[TermNode]]:
    """Deduplicates terms per branch, drops contradictory branches, and enforces >=1 positive tag."""
    valid_clauses: list[list[TermNode]] = []
    seen_signatures: set[tuple[tuple[str, bool], ...]] = set()

    for clause in raw_clauses:
        deduped: list[TermNode] = []
        term_states: dict[str, bool] = {}
        contradiction = False

        for term in clause:
            key = term.text.lower()
            if key in term_states:
                if term_states[key] != term.negated:
                    contradiction = True
                    break
                continue
            term_states[key] = term.negated
            deduped.append(term)

        if contradiction or not deduped:
            continue

        sig = tuple(sorted((t.text.lower(), t.negated) for t in deduped))
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)
        valid_clauses.append(deduped)

    if not valid_clauses:
        raise QuerySyntaxError("Query has no satisfiable branches (contradictory conditions).")

    for clause in valid_clauses:
        has_positive_tag = any((not t.negated) and (not is_meta_term(t.text)) for t in clause)
        if not has_positive_tag:
            raise QuerySyntaxError(
                "Every branch must contain at least one positive tag (cannot search using only exclusions or meta-filters)."
            )

    return valid_clauses


def parse_query_to_dnf(query: str) -> list[list[TermNode]]:
    """Parses a user query into validated DNF branches."""
    tokens = tokenize_query(query.strip())
    ast = _Parser(tokens).parse()
    nnf = _to_nnf(ast)
    raw_clauses = _expand_dnf(nnf)
    return _simplify_and_validate_clauses(raw_clauses)


def format_clause(clause: list[TermNode]) -> str:
    """Formats a single flat AND/NOT clause into a space-separated tag string."""
    return " ".join(f"-{t.text}" if t.negated else t.text for t in clause)


def _normalize_term_for_site(term: TermNode, site: str) -> TermNode:
    """Validates and normalizes a single term for a target platform."""
    site_key = site.lower().strip()
    low = term.text.lower()

    if site_key == "nz":
        if is_meta_term(term.text):
            raise UnsupportedSiteFilterError(
                site_key,
                f"meta-filter '{term.text}' is not supported by Nozomi.la static indexes",
            )
        if has_wildcard(term.text):
            raise UnsupportedSiteFilterError(
                site_key,
                f"wildcard '{term.text}' is not supported by Nozomi.la",
            )
        return term

    if site_key == "rp":
        if low.startswith(("rating:", "score:", "score>", "score<")):
            raise UnsupportedSiteFilterError(
                site_key,
                f"filter '{term.text}' is not supported by Rule34.paheal.net",
            )
        return term

    if site_key == "gb":
        if low.startswith("rating:"):
            val = low.split(":", 1)[1]
            rating_map = {
                "safe": "general",
                "s": "general",
                "g": "general",
                "q": "questionable",
                "e": "explicit",
            }
            mapped = rating_map.get(val, val)
            return TermNode(f"rating:{mapped}", negated=term.negated)
        return term

    return term


def compile_query_for_site(query: str, site: str) -> list[str]:
    """
    Parses `query` and returns flat AND/NOT branch strings ready for `site`.
    Raises QuerySyntaxError on invalid syntax, or UnsupportedSiteFilterError if
    the query uses filters not supported on `site`.
    """
    clauses = parse_query_to_dnf(query)
    compiled: list[str] = []
    for clause in clauses:
        normalized = [_normalize_term_for_site(t, site) for t in clause]
        compiled.append(format_clause(normalized))
    return compiled
