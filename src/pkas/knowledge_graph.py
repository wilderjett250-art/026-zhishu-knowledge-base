"""Local topic index. Labels guide retrieval, never establish a fact."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from functools import lru_cache

from pkas.graph_seed import ALSO, OUTLINE, RELATED, TOPICS

VERSION = hashlib.sha256(("topic-v2" + OUTLINE + TOPICS + ALSO + RELATED).encode()).hexdigest()


def normal(text):
    folded = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.sub(r"(?<=[a-z])[-‐‑](?=[a-z])", " ", folded).split())


class Vocabulary:
    def __init__(self, outline=OUTLINE, topics=TOPICS, also=ALSO, related=RELATED):
        self.names = {}
        self.aliases = {}
        self.edges = set()
        self.children = {}
        self.parents = {}
        self.roots = set()
        for line in (outline + "\n" + topics).splitlines():
            if not line.strip():
                continue
            parent, *tokens = line.split()
            for token in tokens:
                key, name, *other = token.split(":")
                if key in self.names:
                    raise ValueError("Duplicate concept")
                self.names[key] = name
                for alias in [key, name, *other]:
                    label = normal(alias.replace("_", " "))
                    if not label or self.aliases.setdefault(label, key) != key:
                        raise ValueError(f"Ambiguous label: {label}")
                if parent == "root":
                    self.roots.add(key)
                else:
                    self._edge(key, parent, "primary")
        for text, kind in ((also, "broader"), (related, "related")):
            for line in text.strip().splitlines():
                self._edge(*line.split(), kind)

        def visit(node, stack):
            if node in stack:
                raise ValueError("Cycle in hierarchy")
            for parent in self.parents.get(node, ()):
                visit(parent, stack | {node})

        for key in self.names:
            visit(key, set())

        # First-character buckets avoid trying the entire vocabulary at each byte.
        groups = {}
        for label in self.aliases:
            groups.setdefault(label[0], []).append(label)
        parts = []
        for first, labels in groups.items():
            tails = []
            for label in sorted(labels, key=lambda item: (-len(item), item)):
                tail = re.escape(label[1:])
                if label[-1].isascii():
                    tail += r"(?![a-z0-9_])"
                tails.append(tail)
            start = r"(?<![a-z0-9_])" if first.isascii() else ""
            parts.append(start + re.escape(first) + "(?:" + "|".join(tails) + ")")
        self.pattern = re.compile("|".join(parts))

    def _edge(self, child, parent, kind):
        if child == parent or child not in self.names or parent not in self.names:
            raise ValueError("Unknown or circular endpoint")
        if kind == "related":
            child, parent = sorted((child, parent))
        else:
            if child in self.children.setdefault(parent, set()):
                raise ValueError("Duplicate parent")
            self.children[parent].add(child)
            self.parents.setdefault(child, set()).add(parent)
        if (child, parent, kind) in self.edges:
            raise ValueError("Duplicate relationship")
        self.edges.add((child, parent, kind))

    def matches(self, text):
        return {self.aliases[m[0]] for m in self.pattern.finditer(normal(text))}

    def plan(self, query):
        # Never discard a version, name, negation or other unmatched qualifier.
        text = normal(query)
        if not text or len(text) > 128:
            return {}
        rest = self.pattern.sub(" ", text)
        rest = re.sub(
            r"我之前有哪些项目用过|哪些项目用到过|哪些项目用了|哪些项目用过|帮我找一下|有没有关于",
            "",
            rest,
        )
        if re.sub(
            r"查找|搜索|有关|关于|相关|资料|文档|哪些|包含|请问|[的与和、，,？?\s]", "", rest
        ):
            return {}
        keys = self.matches(text)
        if not 1 <= len(keys) <= 3 or keys & self.roots:
            return {}
        # A single bounded hop, not a recursive OR over broad subjects.
        result = {}
        for key in sorted(keys):
            children = self.children.get(key, set())
            result[key] = {key: 0}
            if len(children) <= 10:
                result[key].update({node: 1 for node in sorted(children) if node not in keys})
        return result


@lru_cache(maxsize=1)
def vocabulary():
    return Vocabulary()
