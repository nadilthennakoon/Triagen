"""Minimum specialist coverage derived from the full PR, independent of the prompt sample."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from server.domains.github.schemas import PRDiffContext

SPECIALISTS = ("security", "style", "test_coverage", "codebase_context")
CODE = frozenset(
    [
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".mts",
        ".cts",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".cs",
        ".rb",
        ".php",
        ".c",
        ".cpp",
        ".h",
        ".swift",
        ".scala",
        ".sql",
        ".sh",
        ".vue",
        ".svelte",
        ".dart",
        ".ex",
        ".exs",
        ".lua",
        ".r",
    ]
)
MANIFESTS = frozenset(
    [
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "pipfile",
        "pipfile.lock",
        "go.mod",
        "go.sum",
        "cargo.toml",
        "cargo.lock",
        "gemfile",
        "gemfile.lock",
        "pom.xml",
        "build.gradle",
        "composer.json",
        "composer.lock",
    ]
)
SECURITY_PATH = re.compile(
    r"(^|[./_-])(api|auth|authentication|authorization|permissions?|security|session|"
    r"tokens?|credentials?|secrets?|database|db|migrations?|backend|server)([./_-]|$)"
)
TEST_INTENT = re.compile(r"\b(tests?|testing|assertions?|coverage|regressions?)\b", re.I)
ASSERTION = re.compile(r"^[+-].*\b(assert\w*|expect|should|fail)\b", re.M)


@dataclass(frozen=True)
class RoutingPolicy:
    required: tuple[str, ...]
    categories: tuple[str, ...]
    incomplete: bool


def routing_policy(context: PRDiffContext, *, has_context: bool = False) -> RoutingPolicy:
    required: set[str] = set()
    categories: set[str] = set()
    incomplete = not context.files or len(context.files) < context.changed_files_count
    test_intent = TEST_INTENT.search(f"{context.title} {context.description}")
    for file in context.files:
        path = PurePosixPath(file.filename.lower().replace("\\", "/"))
        name = path.name
        if path.suffix in {".md", ".mdx", ".rst", ".adoc"} or name in {"readme", "license"}:
            categories.add("documentation")
            continue
        if name in MANIFESTS or (
            name.startswith("requirements") and path.suffix in {".txt", ".in"}
        ):
            required.add("security")
            categories.add("dependencies")
            continue
        if name.startswith(".env") or path.suffix in {".pem", ".key", ".p12"}:
            required.add("security")
            categories.add("credentials")
            continue
        if path.suffix not in CODE:
            if SECURITY_PATH.search(str(path)):
                required.add("security")
                categories.add("security configuration")
            else:
                categories.add("other")
            continue
        required.add("style")
        is_test = (
            bool({"tests", "test", "__tests__", "spec", "specs"} & set(path.parts))
            or name.startswith("test_")
            or path.stem.endswith(("_test", ".test", ".spec", "_spec"))
        )
        if is_test:
            categories.add("test code")
            if test_intent or ASSERTION.search(file.patch or ""):
                required.add("test_coverage")
                categories.add("test requirements or assertions")
            continue
        categories.add("production code")
        required.add("test_coverage")
        frontend = bool({"client", "frontend", "ui", "components"} & set(path.parts))
        if not frontend or SECURITY_PATH.search(str(path)):
            required.add("security")
            categories.add("backend or security-sensitive code")
    if has_context:
        required.add("codebase_context")
        categories.add("repository context")
    return RoutingPolicy(
        required=tuple(name for name in SPECIALISTS if name in required),
        categories=tuple(sorted(categories)),
        incomplete=incomplete,
    )


def normalize_routes(value: object) -> tuple[list[str], bool]:
    """Keep valid recommendations in order and identify malformed lists."""
    if not isinstance(value, list):
        return [], False
    routes = []
    valid = True
    for item in value:
        name = item.strip().lower() if isinstance(item, str) else ""
        if name == "tests":
            name = "test_coverage"
        if name not in SPECIALISTS:
            valid = False
        elif name not in routes:
            routes.append(name)
    return routes, valid
