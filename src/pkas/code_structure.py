"""Line ranges over original source. No import, evaluation or generated content."""

import ast
import re

LANGUAGES = {
    ".py": "python",
    ".java": "java",
    ".js": "javascript",
    ".ts": "typescript",
    ".jsx": "javascript",
    ".tsx": "typescript",
}
_SYMBOL = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _python(text):
    def start(node):
        return min([node.lineno, *(d.lineno for d in node.decorator_list)])

    def visit(node, prefix):
        name = prefix + node.name
        kind = (
            "class"
            if isinstance(node, ast.ClassDef)
            else "async_function"
            if isinstance(node, ast.AsyncFunctionDef)
            else "function"
        )
        cursor = start(node)
        # A class contributes only its own fields/header, never a copy of its methods.
        # A local closure stays with the enclosing function and its captured variables.
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, _SYMBOL):
                    if cursor < start(child):
                        yield cursor, start(child) - 1, kind, name
                    yield from visit(child, name + ".")
                    cursor = child.end_lineno + 1
        if cursor <= node.end_lineno:
            yield cursor, node.end_lineno, kind, name

    for node in ast.parse(text).body:
        if isinstance(node, _SYMBOL):
            yield from visit(node, "")


_IDENT = r"[A-Za-z_$][\w$]*"
_CLASS = re.compile(r"\b(?:class|interface|enum|record)\s+(" + _IDENT + r")\b")
_METHOD = re.compile(
    r"(?:(?:public|private|protected|static|final|override|async|export|default|"
    r"synchronized|abstract|readonly|function|native|get|set)\s+)*"
    r"(?:[\w.$<>\[\],?]+\s+)?(" + _IDENT + r")\s*\([^;{}]*\)"
    r"\s*(?:(?::|throws\s+)[\w.$<>\[\],? ]+)?\s*$"
)
_ARROW = re.compile(
    r"(?:export\s+)?(?:const|let|var)\s+(" + _IDENT + r")\s*=\s*(?:async\s+)?"
    r"(?:\([^;{}]*\)|" + _IDENT + r")\s*=>\s*$"
)
_CONTROL = {"if", "for", "while", "switch", "catch", "try", "synchronized", "return", "new"}


def _masked(text):
    """Mask comments and literals without changing offsets. Decline ambiguous slash syntax."""
    out = list(text)
    i = 0
    while i < len(text):
        c = text[i]
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
        elif text.startswith("/*", i):
            end = text.index("*/", i + 2) + 2
        elif c in ("'", '"', chr(96)):
            end = i + 1
            while end < len(text) and text[end] != c:
                end += 2 if text[end] == "\\" else 1
            if end >= len(text):
                raise ValueError("unclosed literal")
            end += 1
        elif c == "/" and (i == 0 or text[i - 1] in "(=:,!["):
            raise ValueError("ambiguous regex")
        else:
            i += 1
            continue
        for pos in range(i, end):
            if text[pos] != "\n":
                out[pos] = " "
        i = end
    return "".join(out)


def _braced(text):
    stack = []
    for line, row in enumerate(_masked(text).split("\n"), 1):
        for brace in re.finditer("[{}]", row):
            if brace[0] == "{":
                head = row[: brace.start()].strip()
                kind = name = ""
                if not stack or stack[-1][0] == "class":
                    owner = stack[-1][1] + "." if stack else ""
                    cls = _CLASS.search(head)
                    func = _ARROW.fullmatch(head) or _METHOD.fullmatch(head)
                    if cls:
                        kind, name = "class", owner + cls[1]
                    elif (
                        func
                        and func[1] not in _CONTROL
                        and not (set(head.split("(", 1)[0].split()) & _CONTROL)
                    ):
                        kind, name = "function", owner + func[1]
                stack.append((kind, name, line))
            elif stack:
                kind, name, start = stack.pop()
                if kind == "function" and re.fullmatch(r"\s*;?\s*", row[brace.end() :]):
                    yield start, line, kind, name
            else:
                raise ValueError("unbalanced closing brace")
    if stack:
        raise ValueError("unclosed block")


def regions(text, extension):
    if extension not in LANGUAGES:
        return []
    try:
        return list(_python(text) if extension == ".py" else _braced(text))
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None


def fragments(text, locator, target):
    """Split overlong symbols on line boundaries, except for individual giant lines."""
    if target < 1:
        raise ValueError("Code chunk size must be positive")
    prefix, span = locator.rsplit(":", 1)
    line = int(span.split("-")[0])
    pos = 0
    while pos < len(text):
        stop = min(pos + target, len(text))
        if stop < len(text) and text[stop] != "\n":
            boundary = text.rfind("\n", pos + 1, stop)
            if boundary > pos:
                stop = boundary
        fragment = text[pos:stop]
        last = line + fragment.count("\n")
        if fragment.strip():
            yield fragment, f"{prefix}:{line}-{last}/chars:{pos}-{stop}"
        line = last
        pos = stop
        if pos < len(text) and text[pos] == "\n":
            line += 1
            pos += 1
