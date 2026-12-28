"""Deterministic local tools available to the investigation step. They never raise: errors become text."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.tools import StructuredTool

from app.core.config import DEFAULT_DEPENDENCY_POLICY
from app.core.heuristic import normalize_package
from app.core.llm import ToolResult
from app.core.scopes import fold, scope_of
from app.rag.embeddings import tokenize
from app.rag.store import KnowledgeStore
from app.schemas import Citation

_BACKTICK = re.compile(r"`([^`]+)`")
_LIST_ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*+])\s+(.+)$")
_DIFF_FILE = re.compile(r"^(?:diff --git a/\S+ b/(\S+)|\+\+\+ b/(\S+))")


def _list_items(text: str) -> list[str]:
    return [m.group(1).strip() for line in text.splitlines() if (m := _LIST_ITEM.match(line))]


def diff_files(diff: str) -> list[str]:
    """Paths a unified diff touches, in order of appearance."""
    files: list[str] = []
    for line in diff.splitlines():
        if (m := _DIFF_FILE.match(line)) and (path := m.group(1) or m.group(2)) not in files:
            files.append(path)
    return files


def names_source(name: str, source: str) -> bool:
    """True when `name` (DEPENDENCY_POLICY_SOURCE) points at `source`, a path in the knowledge base.

    `name` is the start of a file name (`ADR-014`, `0003-dependencies.md`), optionally led by the file's last
    folders (`adr/0003`). Case-insensitive. The file-name part must end where a word ends (before `-`, `_`,
    `.` or the end of the name), so `ADR-001` names `ADR-001-tech-stack.md` but not `ADR-0010-caching.md`.
    """
    want = fold(name).split("/")
    have = fold(source).split("/")
    if len(want) > len(have) or have[len(have) - len(want) : -1] != want[:-1]:
        return False
    file, prefix = have[-1], want[-1]
    return file.startswith(prefix) and (len(file) == len(prefix) or not file[len(prefix)].isalnum())


def path_query(path: str) -> str:
    """`app/payments/retry_client.py` -> `app payments retry client py`: a search query from a file path."""
    return " ".join(w for w in re.split(r"[/\\_.-]+", path) if w)


class KnowledgeToolKit:
    """Tools bound to one request: the store, its (redacted) context, scopes and excluded documents.

    They read the rule layer only: their results can become citations, and background never may.
    """

    def __init__(
        self,
        store: KnowledgeStore,
        context: str = "",
        scopes: Sequence[str] = (),
        exclude: Sequence[str] = (),
        per_source: int | None = None,
        k: int = 4,
        dependency_policy: str = DEFAULT_DEPENDENCY_POLICY,
    ) -> None:
        self._store = store
        self._policy = dependency_policy  # DEPENDENCY_POLICY_SOURCE
        self._k = k  # passages per search_knowledge_base call (RETRIEVAL_K)
        self._context = context
        self._scopes = list(scopes)
        self._exclude = list(exclude)  # exact paths, already resolved from the request's patterns
        self._per_source = per_source  # MAX_CITATIONS_PER_SOURCE
        self._tools: dict[str, tuple[Callable[..., ToolResult], str]] = {
            "search_knowledge_base": (
                self.search_knowledge_base,
                "Semantic search over the engineering knowledge base (ADRs, runbooks, standards).",
            ),
            "check_dependency_policy": (
                self.check_dependency_policy,
                "Check whether a Python package is approved, forbidden or unknown per the dependency "
                f"policy ({dependency_policy}).",
            ),
            "get_runbook": (self.get_runbook, "Fetch the runbook best matching a service name or symptom."),
            "diff_stats": (
                self.diff_stats,
                "Summarise the request's diff: files, added/removed lines, risky paths. Context is optional.",
            ),
        }

    # ---- dispatch --------------------------------------------------------------------------------
    def langchain_tools(self) -> list[Any]:
        return [
            StructuredTool.from_function(func=fn, name=name, description=desc)
            for name, (fn, desc) in self._tools.items()
        ]

    def run(self, name: str, args: dict[str, Any]) -> ToolResult:
        entry = self._tools.get(name)
        if entry is None:
            return ToolResult(name=name, args=args, text=f"error: unknown tool {name!r}")
        try:
            return entry[0](**{k: str(v)[:2000] for k, v in args.items()})
        except Exception as exc:  # a broken tool must not break the verdict
            return ToolResult(name=name, args=args, text=f"error: {type(exc).__name__}")

    # ---- tools -----------------------------------------------------------------------------------
    def search_knowledge_base(self, query: str) -> ToolResult:
        hits = self._store.search(
            query,
            k=self._k,
            scopes=self._scopes,
            exclude=self._exclude,
            layer="rule",
            per_source=self._per_source,
        )
        lines = [
            f"- [{c.source} § {c.heading.split(' > ')[-1]}] ({c.score:.2f}) {c.snippet[:300]}" for c in hits
        ]
        text = "\n".join(lines) or "no matching documents"
        return ToolResult("search_knowledge_base", {"query": query}, text, {"hits": len(hits)}, hits)

    def _documents(self) -> list[str]:
        """Visible documents, best match first: a team's own policy wins over the company-wide one."""
        visible = self._store.list_documents(scopes=self._scopes, layer="rule")
        return sorted((d for d in visible if d not in self._exclude), key=self._rank)

    def _rank(self, source: str) -> tuple[int, int, str]:
        scope = scope_of(source)
        depth = scope.count("/") + 1 if scope else 0
        if not self._scopes:
            return (0, depth, source)  # whole knowledge base: company-wide documents first
        if scope in self._scopes:
            return (0, 0, source)
        if any(s.startswith(f"{scope}/") for s in self._scopes) or not scope:
            return (1, -depth, source)  # a folder above the requested scope: nearest first
        return (2, depth, source)  # a sub-scope below it

    def _find_source(self, name: str) -> str | None:
        return next((d for d in self._documents() if names_source(name, d)), None)

    def check_dependency_policy(self, package: str) -> ToolResult:
        name = normalize_package(package)
        args = {"package": package}
        source = self._find_source(self._policy)
        if source is None:
            return ToolResult(
                "check_dependency_policy",
                args,
                f"no dependency policy ({self._policy}) in the knowledge base",
                {"package": name, "status": "unknown"},
            )
        for heading, text in self._store.get_sections(source):
            section = heading.split(" > ")[-1].lower()
            kind = (
                "approved"
                if "approved" in section
                else "forbidden"
                if ("forbidden" in section or "discouraged" in section)
                else None
            )
            if kind is None:
                continue
            for item in _list_items(text):
                names = {normalize_package(n) for n in _BACKTICK.findall(item.split("—")[0])}
                if name in names:
                    others = [n for n in _BACKTICK.findall(item) if normalize_package(n) != name]
                    alternative = others[0] if others else ""
                    data = {
                        "package": name,
                        "status": kind,
                        "reason": item,
                        "source": source,
                        "alternative": f"Use `{alternative}` instead."
                        if alternative and kind == "forbidden"
                        else "",
                    }
                    cite = Citation(source=source, heading=heading, snippet=item, score=1.0)
                    return ToolResult(
                        "check_dependency_policy", args, f"{name}: {kind} — {item}", data, [cite]
                    )
        return ToolResult(
            "check_dependency_policy",
            args,
            f"{name}: not on the approved list (unknown)",
            {"package": name, "status": "unknown", "source": source},
        )

    def get_runbook(self, service: str) -> ToolResult:
        runbooks = [d for d in self._documents() if d.split("/")[-1].upper().startswith("RUNBOOK")]
        args = {"service": service}
        if not runbooks:
            return ToolResult("get_runbook", args, "no runbooks in the knowledge base")
        wanted = set(tokenize(service))
        by_name = max(runbooks, key=lambda d: len(wanted & set(tokenize(d.removesuffix(".md")))))
        source = by_name if wanted & set(tokenize(by_name.removesuffix(".md"))) else None
        hits: list[Citation] = []
        if source is None:
            found = self._store.search(service, k=8, scopes=self._scopes, exclude=self._exclude, layer="rule")
            hits = [c for c in found if c.source in runbooks]
            source = hits[0].source if hits else None
        if source is None:
            return ToolResult("get_runbook", args, f"no runbook matches {service!r}")
        sections = self._store.get_sections(source)
        data: dict[str, Any] = {"source": source, "steps": [], "causes": [], "symptoms": []}
        for heading, text in sections:
            title = heading.split(" > ")[-1].lower()
            key = (
                "steps"
                if any(w in title for w in ("fix", "step", "mitigation", "resolution"))
                else ("causes" if "cause" in title else "symptoms" if "symptom" in title else None)
            )
            if key:
                data[key] += _list_items(text)
        best = self._store.search(service, k=1, source=source, min_score=0.0)
        score = best[0].score if best else 0.0
        fix = next(((h, t) for h, t in sections if "fix" in h.lower() or "step" in h.lower()), sections[0])
        cite = Citation(source=source, heading=fix[0], snippet=fix[1][:600], score=score)
        text = self._store.get_document(source) or ""
        return ToolResult("get_runbook", args, text[:4000], data, [cite])

    def diff_stats(self, context: str = "") -> ToolResult:
        diff = context or self._context
        files = diff_files(diff)
        added = removed = 0
        for line in diff.splitlines():
            if _DIFF_FILE.match(line):
                continue
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        lowered = [f.lower() for f in files]
        data = {
            "files": files[:50],
            "added": added,
            "removed": removed,
            "changed_lines": added + removed,
            "touches_migrations": any("migration" in f or "alembic" in f for f in lowered),
            "touches_auth": any("auth" in f or "security" in f for f in lowered),
            "touches_dependencies": any(
                f.endswith(("pyproject.toml", "requirements.txt", "uv.lock")) for f in lowered
            ),
            "touches_tests": any("test" in f for f in lowered),
        }
        flags = [k for k, v in data.items() if k.startswith("touches_") and v]
        text = (
            f"{len(files)} file(s), +{added}/-{removed} lines; flags: {', '.join(flags) or 'none'}; "
            f"files: {', '.join(files[:10])}"
        )
        return ToolResult(
            "diff_stats",
            {"context": "<request context>"} if not context else {"context": "<inline>"},
            text,
            data,
        )
