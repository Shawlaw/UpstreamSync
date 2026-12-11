"""Executable checks for public files: no internal material, no CJK, no dangling document links.

The repository is published, so internal task material, agent names, model route names, host
paths, internal task ids, review labels, private-language text and citations to documents that do
not exist are all disclosures or dead references. This module turns those rules into CI failures.
It has four scopes:

* **hard markers** (``.agent-local``, ``taskpack``, ``TASKS.json``, agent names, model/route
  names, host paths, operator-only notes) apply to **every tracked text file**, driven by
  ``git ls-files`` so ``tools/``, root files and new top-level directories are covered. File
  *names* are checked too. Each finding is a ``(file, line, marker)`` tuple.
* **internal task ids and review labels** (``U05``, ``U07-F1``, ``U05R2-F1``, ``SCAN-R1-F4``,
  ``review round 3``, ``review F1``) apply only to the **public-facing** set — ``README.md``,
  ``CHANGELOG.md``, ``AGENTS.md``, ``docs/**``, ``examples/**`` and ``.github/workflows/**``.
  Source and test modules keep their ``(task U05)``-style history.
* **CJK text** is forbidden outside ``contracts/**`` and ``tests/**``, except inside a
  ``PROTOCOL.md §<section>`` citation: those section names belong to the public frozen contract.
  Test files may contain CJK test data for UTF-8 handling (``tests/`` is exempt as a whole).
* **dangling document references**: every ``something.md`` path mentioned outside URLs must
  resolve to a tracked file (root-relative, then relative to the mentioning file, then a unique
  basename). This catches citations to documents that were never published.

Three files are exempt from the *hard-marker* rule, and only on the exact lines where they must
name the material to guard it: the CI audit step in ``.github/workflows/ci.yml``, the
repository-hygiene guard and the secret-hygiene guard. The scanner module itself is exempt because
it is the definition of the markers (it cannot both contain the list and pass it). Everything else,
including every other test and workflow file, is scanned.

Remaining limits (documented, not hidden): marker matching is literal, so homoglyphs and
zero-width characters can still hide a word; the CJK and dangling-reference rules are structural
checks, not translations; and the frozen ``contracts/**`` bundle is exempt from the CJK rule
because it is an existing, hash-pinned bilingual document that must not be edited.

The allow-list is deliberate: ``CamDeck``, ``AgentLoop`` and ``go2rtc`` are named in the already
public contract (``contracts/issue-task/v1/INTEGRATION.md`` and ``REFERENCES.md``), so they are
not forbidden here. If a marker moves into that category, remove it from :data:`FORBIDDEN`
*and* say why in the commit message.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
#: Single scanned files at the repository root.
ROOT_FILES = ("README.md", "CHANGELOG.md", "AGENTS.md")
#: Prefixes of the public-facing set, where internal task ids and review labels are forbidden.
PUBLIC_FACING_PREFIXES = ("docs/", "examples/", ".github/workflows/")
#: Prefixes exempt from the CJK rule (the frozen bilingual contract and UTF-8 test data).
CJK_EXEMPT_PREFIXES = ("contracts/", "tests/")
#: Prefixes exempt from the dangling-document rule (frozen contract, synthetic test paths).
REFERENCE_EXEMPT_PREFIXES = ("contracts/", "tests/")
#: The module that defines the marker list; it is the rule, not a violation.
SELF_DEFINITION_FILES = frozenset({"tests/test_public_docs.py"})
#: Hard-marker findings that are allowed only on these exact lines (guards that name the material).
LINE_EXEMPTIONS: dict[str, tuple[re.Pattern[str], ...]] = {
    ".github/workflows/ci.yml": (re.compile(r"git ls-files \| grep -E"),),
    "tests/test_repo_hygiene.py": (
        re.compile(r'^\s*forbidden = \("\.agent-local/"'),
        re.compile(r'^\s*\(REPO_ROOT / "\.agent-local"\)\.mkdir'),
        re.compile(r'^\s*probe = REPO_ROOT / "\.agent-local"'),
        re.compile(r'assert ignored\.returncode == 0, "\.agent-local/probe\.txt'),
    ),
    "tests/test_secrets_hygiene.py": (
        re.compile(r"^\s*and ``\.agent-local/`` is untracked"),
        re.compile(r'^\s*"\.agent-local",$'),
    ),
    # ``.gitignore`` must name the private directory it ignores; only that exact line is exempt.
    ".gitignore": (re.compile(r"^/\.agent-local/$"),),
}

#: Strings that must never appear in a tracked text file.  Matching is case-insensitive unless the
#: marker is listed in :data:`CASE_SENSITIVE` (``handoff`` is legitimate public terminology; the
#: internal ``HANDOFF`` document name is not, and ``TASKS.json`` (the internal task file) is
#: distinct from the lower-case ``tasks.json`` export artefact).
FORBIDDEN: tuple[str, ...] = (
    # private agent workspace / task material
    ".agent-local",
    "taskpack",
    "PROGRESS.json",
    "TASKS.json",
    "HANDOFF",
    "HIGH_GATE",
    "blocking_high_gate",
    "worker_tier",
    "review_tier",
    "max_repair_rounds",
    "WAIT_DEPENDENCY",
    "START_PROMPT",
    "START_HERE",
    "REVIEW_PROMPT",
    "BOOTSTRAP.md",
    "AGENT_RULES",
    "RESUME.md",
    # names used only by the internal multi-agent process
    "impl-u09",
    "review-u09",
    "agent-1",
    "agent-2",
    "subagent",
    # model / route names that must not appear in public documentation
    "glm-",
    "freefirstly",
    "gpt-6",
    "zhipu",
    "magpie",
    "codex",
    # host paths and worktree names
    "UpstreamSync-wt",
    "LocalAgentWorkspace",
    # operator-only notes
    "operator instruction",
    "binding brief",
    "this brief",
    "Do not push, merge or open PRs",
)

#: Markers that are matched case-sensitively.  ``HANDOFF`` (an internal document) is distinct
#: from ``handoff``/``HANDOFF_DIRECTORY`` (public terminology in the consumer example).
CASE_SENSITIVE = frozenset({"HANDOFF", "HIGH_GATE", "TASKS.json"})

#: Structural agent names (``impl-u09``, ``review-u07``, ...), not just the literal examples.
AGENT_NAME_PATTERN = re.compile(r"\b(?:impl|review|rev|fix|test)-u[0-9]{2}\b", re.IGNORECASE)

#: Internal task ids and review labels.  Deliberately case-sensitive (an internal ``U05`` is not
#: a lower-case ``u05``) and public-facing only: source/test docstrings may keep ``(task U05)``.
#: Covers the plain (``U09``), suffixed (``U07-F1``), round (``U05R2-F1``) and scan-run
#: (``SCAN-R1-F4``) forms actually used by the project, plus the named review forms.
INTERNAL_LABEL_PATTERN = re.compile(
    r"\bU\d{2}(?:R\d+)?(?:-[A-Z0-9-]+)?\b"
    r"|\b[A-Z]{2,}-R\d+-F\d+\b"
    r"|\breview (?:round \d|F\d)\b"
)

#: The frozen protocol whose section headings are the only valid ``§`` citation names.
PROTOCOL_PATH = REPO_ROOT / "contracts" / "issue-task" / "v1" / "PROTOCOL.md"


def protocol_sections() -> frozenset[str]:
    """The ``## <name>`` headings of the frozen protocol, e.g. ``幂等键``/``Claim 与证据``."""
    headings: list[str] = []
    for line in PROTOCOL_PATH.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match is not None:
            headings.append(match.group(1))
    if not headings:  # pragma: no cover - the frozen file always has them
        raise AssertionError(f"no section headings found in {PROTOCOL_PATH}")
    return frozenset(headings)


def _protocol_known_pattern() -> re.Pattern[str]:
    names = sorted(protocol_sections(), key=len, reverse=True)
    return re.compile(rf"PROTOCOL\.md[\s`'\"]*§(?:{'|'.join(re.escape(name) for name in names)})")


#: A public ``PROTOCOL.md §<section>`` citation (known headings only); CJK inside it is allowed.
PROTOCOL_CITATION = _protocol_known_pattern()
#: The citation introducer; the section name that follows is validated separately.
PROTOCOL_REFERENCE = re.compile(r"PROTOCOL\.md[\s`'\"]*§")

CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+")

#: A ``something.md`` reference in prose, including ``./x.md``, ``/x.md`` and ``FOO.MD`` forms.
MD_REFERENCE = re.compile(
    r"(?<![\w:.-])((?:\.{1,2}/)*/?[A-Za-z0-9_][A-Za-z0-9_./-]*\.md)",
    re.IGNORECASE,
)
#: URLs are masked before reference matching so a URL path is never read as a repository path.
URL = re.compile(r"https?://[^\s<>()\"']+")


# --------------------------------------------------------------------------
# text decoding (UTF-8 by default, UTF-16/32 when a BOM or NUL pattern says so)
# --------------------------------------------------------------------------
def _guess_wide_encoding(data: bytes) -> str | None:
    """Guess a BOM-less UTF-32/UTF-16 byte order from the position of its NUL bytes."""
    length = len(data)
    if length >= 4 and length % 4 == 0:
        groups = [data[index::4] for index in range(4)]
        ratios = [chunk.count(0) / max(1, len(chunk)) for chunk in groups]
        if ratios[1] > 0.8 and ratios[2] > 0.8 and ratios[3] > 0.8:
            return "utf-32-le"
        if ratios[0] > 0.8 and ratios[1] > 0.8 and ratios[2] > 0.8:
            return "utf-32-be"
    if length >= 2 and length % 2 == 0:
        even = data[0::2].count(0) / (length / 2)
        odd = data[1::2].count(0) / (length / 2)
        if odd > 0.8 and even < 0.2:
            return "utf-16-le"
        if even > 0.8 and odd < 0.2:
            return "utf-16-be"
    return None


WIDE_ENCODINGS = ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")


def _plausible_text(text: str) -> bool:
    """True for a decoding that looks like real line-oriented text, not decoded binary.

    Used to choose between competing wide-encoding candidates and to gate the CJK rule on raw
    bytes.  A newline is required so a run of random bytes cannot be mistaken for a document; the
    printable ratio keeps control-character noise out, and the ASCII-or-CJK ratio keeps a text
    made mostly of codepoints that are neither (decoded binary) out.
    """
    if not text or "\x00" in text or "\n" not in text:
        return False
    total = len(text)
    printable = sum(1 for char in text if char.isprintable() or char in "\r\n\t")
    if printable / total < 0.95:
        return False
    ascii_ratio = sum(1 for char in text if ord(char) < 128) / total
    cjk_ratio = (
        sum(
            1
            for char in text
            if "\u3400" <= char <= "\u4dbf" or "\u4e00" <= char <= "\u9fff" or "\uff00" <= char <= "\uffef"
        )
        / total
    )
    return ascii_ratio >= 0.5 or cjk_ratio >= 0.5


def _wide_decodings(data: bytes) -> Iterator[tuple[str, str]]:
    for encoding in WIDE_ENCODINGS:
        try:
            yield encoding, data.decode(encoding)
        except UnicodeDecodeError:
            continue


def decode_text(data: bytes) -> str | None:
    """Decode a file when a text encoding can be established; ``None`` means "not recognizable text".

    UTF-16/32 bodies are decoded whether or not they carry a BOM (a BOM-less wide encoding is
    recognised by its NUL pattern, or by a clean decode that looks like line-oriented text or
    contains a marker).  Returning ``None`` never skips a file: :func:`scan_file` then scans the
    **raw bytes** in ASCII and all four wide encodings for markers and labels, so an undecodable
    or oddly-encoded body can still fail the guard.
    """
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return data.decode("utf-32", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    guessed = _guess_wide_encoding(data)
    if guessed is not None:
        try:
            decoded = data.decode(guessed)
        except UnicodeDecodeError:
            decoded = None
        if decoded is not None and "\x00" not in decoded:
            return decoded
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for _, decoded in _wide_decodings(data):
        if "\x00" in decoded:
            continue
        if scan_hard_markers(decoded) or scan_labels(decoded) or _plausible_text(decoded):
            return decoded
    return None


def scan_undecodable(data: bytes, label: str) -> list[str]:
    """Raw-byte fallback for a file whose text encoding could not be established.

    Every marker and label is searched in ASCII and in all four wide encodings, so the scan can
    never be silenced by choosing an exotic encoding.  The CJK rule runs only on a decoding that
    :func:`_plausible_text` accepts, which keeps small binaries from producing false CJK hits.
    """
    violations: list[str] = []
    for encoding in ("ascii", *WIDE_ENCODINGS):
        text = data.decode(encoding, errors="replace")
        for _, marker in scan_hard_markers(text):
            violations.append(f"{label}: raw {encoding}: forbidden marker {marker!r}")
        if is_public_facing(label):
            for _, found in scan_labels(text):
                violations.append(f"{label}: raw {encoding}: forbidden internal label {found!r}")
    for encoding, decoded in _wide_decodings(data):
        if not _plausible_text(decoded):
            continue
        for _, run in scan_cjk(decoded):
            violations.append(f"{label}: raw {encoding}: CJK text outside a PROTOCOL.md citation: {run!r}")
    return list(dict.fromkeys(violations))


# --------------------------------------------------------------------------
# policy: which rules apply to a path
# --------------------------------------------------------------------------
def is_public_facing(label: str) -> bool:
    """True for the prose/workflow files a consumer reads (not source or test modules)."""
    return label in ROOT_FILES or label.startswith(PUBLIC_FACING_PREFIXES)


def is_cjk_exempt(label: str) -> bool:
    return label.startswith(CJK_EXEMPT_PREFIXES)


def is_reference_exempt(label: str) -> bool:
    return label.startswith(REFERENCE_EXEMPT_PREFIXES)


def _line_exempt(label: str, line: str) -> bool:
    return any(pattern.search(line) for pattern in LINE_EXEMPTIONS.get(label, ()))


# --------------------------------------------------------------------------
# individual scanners
# --------------------------------------------------------------------------
def _contains(text: str, marker: str) -> bool:
    if marker in CASE_SENSITIVE:
        if marker.isidentifier():
            # Whole identifier only: HANDOFF must not fire on HANDOFF_DIRECTORY.
            return re.search(rf"(?<![A-Za-z0-9_]){re.escape(marker)}(?![A-Za-z0-9_])", text) is not None
        return marker in text
    return marker.lower() in text.lower()


def scan_hard_markers(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, marker)`` for every hard marker in ``text``."""
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for marker in FORBIDDEN:
            if _contains(line, marker):
                findings.append((line_number, marker))
        for match in AGENT_NAME_PATTERN.finditer(line):
            findings.append((line_number, match.group(0)))
    return findings


def scan_labels(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, label)`` for every internal task id / review label in ``text``."""
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        findings.extend((line_number, match.group(0)) for match in INTERNAL_LABEL_PATTERN.finditer(line))
    return findings


def scan_cjk(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, run)`` for CJK text outside a **valid** PROTOCOL.md citation.

    ``PROTOCOL_CITATION`` only masks real headings, so ``PROTOCOL.md §不存在的章节`` keeps its
    CJK visible and is reported as a CJK finding as well as an invalid citation.
    """
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        masked = PROTOCOL_CITATION.sub(lambda match: " " * len(match.group(0)), line)
        findings.extend((line_number, match.group(0)) for match in CJK.finditer(masked))
    return findings


def scan_protocol_citations(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, section)`` for every PROTOCOL.md citation that is not a heading.

    The section name is validated against the real ``##`` headings of the frozen protocol:
    ``PROTOCOL.md §幂等键`` is valid, ``PROTOCOL.md §不存在的章节`` is not.
    """
    known = sorted(protocol_sections(), key=len, reverse=True)
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for match in PROTOCOL_REFERENCE.finditer(line):
            rest = line[match.end() :]
            heading = next((name for name in known if rest.startswith(name)), None)
            if heading is not None:
                continue
            token = re.match(r"[^\s`\"'()\[\],;:]+", rest)
            findings.append((line_number, token.group(0) if token else rest[:20]))
    return findings


def _folded(tracked: set[str]) -> dict[str, str]:
    return {name.casefold(): name for name in tracked}


def _resolve_reference(token: str, source: str, tracked: set[str]) -> bool:
    if token.startswith(("http://", "https://")):
        return True
    normalized = token.replace("\\", "/").lstrip("/")
    normalized = re.sub(r"^(?:\./)+", "", normalized)
    candidates = [normalized]
    source_directory = Path(source).parent
    if str(source_directory) not in ("", "."):
        candidates.append((source_directory / normalized).as_posix())
    folded = _folded(tracked)
    for candidate in candidates:
        # Normalise ``docs/../contracts/x.md`` without touching the filesystem.
        parts: list[str] = []
        for part in candidate.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        joined = "/".join(parts)
        if joined in tracked or joined.casefold() in folded:
            return True
    basename = Path(normalized).name
    matches = [name for name in tracked if Path(name).name == basename]
    if len(matches) == 1:
        return True
    case_matches = [name for name in tracked if Path(name).name.casefold() == basename.casefold()]
    return len(case_matches) == 1


def dangling_references(text: str, source: str, tracked: set[str]) -> list[tuple[int, str]]:
    """Return ``(line_number, token)`` for every ``.md`` reference that is not a tracked file."""
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        masked = URL.sub(lambda match: " " * len(match.group(0)), line)
        for match in MD_REFERENCE.finditer(masked):
            token = match.group(1)
            if not _resolve_reference(token, source, tracked):
                findings.append((line_number, token))
    return findings


def _tracked_under(root: Path) -> set[str]:
    ignored = {".git", ".venv", ".pytest_cache", ".ruff_cache", ".mypy_cache", "dist", "__pycache__"}
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and not ignored.intersection(path.relative_to(root).parts)
    }


def _tracked_set(root: Path) -> set[str]:
    """Tracked files for the real repository (git), every file for a scratch test tree."""
    if root == REPO_ROOT:
        return {path.relative_to(root).as_posix() for path in tracked_files()}
    return _tracked_under(root)


# --------------------------------------------------------------------------
# file set and orchestration
# --------------------------------------------------------------------------
def tracked_files() -> list[Path]:
    """Every tracked file (the scan is driven by git, so new top-level paths are covered)."""
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [REPO_ROOT / name for name in result.stdout.split("\0") if name]


def check_filename(label: str) -> list[str]:
    """Hard markers and public-facing labels must not appear in a file name either."""
    violations: list[str] = []
    for marker in FORBIDDEN:
        if _contains(label, marker):
            violations.append(f"{label}: forbidden marker {marker!r} in the file name")
    for match in AGENT_NAME_PATTERN.finditer(label):
        violations.append(f"{label}: forbidden agent name {match.group(0)!r} in the file name")
    if is_public_facing(label):
        for match in INTERNAL_LABEL_PATTERN.finditer(label):
            violations.append(f"{label}: forbidden internal label {match.group(0)!r} in the file name")
    return violations


def scan_file(path: Path, *, root: Path | None = None, tracked: set[str] | None = None) -> list[str]:
    """All violations for one file (content rules per path policy, plus its file name)."""
    base = REPO_ROOT if root is None else root
    tracked_set = _tracked_set(base) if tracked is None else tracked
    try:
        label = path.relative_to(base).as_posix()
    except ValueError:  # pragma: no cover - a test passing an outside path
        label = str(path)
    violations: list[str] = check_filename(label)
    if label in SELF_DEFINITION_FILES:
        return violations
    try:
        data = path.read_bytes()
    except OSError as exc:  # pragma: no cover - unreadable tree only
        return violations + [f"{label}: unreadable ({exc})"]
    text = decode_text(data)
    if text is None:
        # Never skip a file: scan the raw bytes in every supported encoding instead.
        return violations + scan_undecodable(data, label)

    for line_number, marker in scan_hard_markers(text):
        line = text.splitlines()[line_number - 1]
        if not _line_exempt(label, line):
            violations.append(f"{label}:{line_number}: forbidden marker {marker!r}")
    if is_public_facing(label):
        for line_number, found in scan_labels(text):
            violations.append(f"{label}:{line_number}: forbidden internal label {found!r}")
    if not is_cjk_exempt(label):
        for line_number, section in scan_protocol_citations(text):
            violations.append(
                f"{label}:{line_number}: PROTOCOL.md citation names a section that is "
                f"not a heading: {section!r}"
            )
        for line_number, run in scan_cjk(text):
            violations.append(f"{label}:{line_number}: CJK text outside a PROTOCOL.md citation: {run!r}")
    if not is_reference_exempt(label):
        for line_number, token in dangling_references(text, label, tracked_set):
            violations.append(f"{label}:{line_number}: dangling document reference {token!r}")
    return violations


def scan_files(files: Iterable[Path], *, root: Path | None = None) -> list[str]:
    """All violations for a set of files (see :func:`scan_file` for the per-path policy)."""
    base = REPO_ROOT if root is None else root
    tracked = _tracked_set(base)
    violations: list[str] = []
    for path in files:
        violations.extend(scan_file(path, root=base, tracked=tracked))
    return violations


# --------------------------------------------------------------------------
# the repository as it is committed
# --------------------------------------------------------------------------
def test_public_tree_is_free_of_internal_material_cjk_and_dead_links() -> None:
    violations = scan_files(tracked_files())
    assert not violations, "public-tree violations:\n" + "\n".join(violations)


def test_every_tracked_file_is_scanned() -> None:
    """The scan is driven by ``git ls-files``: nothing tracked can be silently outside it."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    tracked = {name for name in listed.stdout.split("\0") if name}
    scanned = {path.relative_to(REPO_ROOT).as_posix() for path in tracked_files()}
    assert scanned == tracked
    # ``tools/``, a root file and a workflow file are covered explicitly (not just five roots).
    for expected in ("tools/release.py", "pyproject.toml", ".github/workflows/watch.yml"):
        assert expected in scanned, f"{expected} is not in the scanned set"


def test_required_public_documents_exist() -> None:
    expected = {
        "README.md",
        "CHANGELOG.md",
        "AGENTS.md",
        "docs/architecture.md",
        "docs/design.md",
        "docs/security.md",
        "docs/workflow.md",
        "docs/local-consumer.md",
        "docs/runbook.md",
        "docs/upgrading.md",
        "docs/error-handling.md",
        "docs/PINS.md",
        "docs/acceptance.md",
        "examples/tools.lock.toml",
    }
    tracked = {path.relative_to(REPO_ROOT).as_posix() for path in tracked_files()}
    missing = sorted(expected - tracked)
    assert not missing, f"required public documents are missing or untracked: {missing}"


# --------------------------------------------------------------------------
# the scanners must be able to fail: hard markers
# --------------------------------------------------------------------------
@pytest.mark.parametrize("marker", FORBIDDEN)
def test_scanner_detects_every_forbidden_marker(marker: str) -> None:
    findings = scan_hard_markers(f"first line\nplanted {marker} marker\nlast line")
    assert (2, marker) in findings, f"the scanner does not detect {marker!r}"


@pytest.mark.parametrize("agent_name", ["impl-u09", "review-u07", "impl-u01"])
def test_scanner_detects_agent_names(agent_name: str) -> None:
    findings = scan_hard_markers(f"{agent_name} handled this")
    assert findings and findings[0][0] == 1


def test_marker_in_a_file_name_is_detected(tmp_path: Path) -> None:
    planted = tmp_path / "docs" / "taskpack.md"
    planted.parent.mkdir()
    planted.write_text("harmless\n", encoding="utf-8")
    violations = scan_file(planted, root=tmp_path)
    assert any("file name" in violation and "taskpack" in violation for violation in violations)


def test_marker_in_a_new_top_level_or_tool_path_is_detected(tmp_path: Path) -> None:
    relatives = ("notes/brief.md", "tools/notes.md", "CONTRIBUTING.md", ".github/PULL_REQUEST_TEMPLATE.md")
    for relative in relatives:
        planted = tmp_path / relative
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_text("see D:\\LocalAgentWorkspace and .agent-local\n", encoding="utf-8")
    violations = scan_files(
        [
            tmp_path / "notes" / "brief.md",
            tmp_path / "tools" / "notes.md",
            tmp_path / "CONTRIBUTING.md",
            tmp_path / ".github" / "PULL_REQUEST_TEMPLATE.md",
        ],
        root=tmp_path,
    )
    assert len(violations) >= 3


def test_utf16_body_is_decoded_and_scanned(tmp_path: Path) -> None:
    planted = tmp_path / "docs" / "utf16.md"
    planted.parent.mkdir()
    planted.write_bytes("harmless\nplanted codex marker\n".encode("utf-16"))
    violations = scan_file(planted, root=tmp_path)
    assert any("codex" in violation for violation in violations), violations


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_bomless_wide_encoding_is_decoded_and_scanned(tmp_path: Path, encoding: str) -> None:
    """A file cannot evade the scan by being saved as BOM-less UTF-16 or UTF-32."""
    planted = tmp_path / "docs" / f"wide-{encoding}.md"
    planted.parent.mkdir()
    planted.write_bytes("harmless\nplanted codex marker\n".encode(encoding))
    violations = scan_file(planted, root=tmp_path)
    assert any("codex" in violation for violation in violations), (encoding, violations)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_low_nul_ratio_wide_body_cannot_hide_a_marker(tmp_path: Path, encoding: str) -> None:
    """Reproduces the evasion: mostly CJK UTF-16 text leaves too few NULs for the pattern heuristic."""
    body = "\u666e\u901a\u6587\u672c" * 100 + "\ncodex\n"
    planted = tmp_path / "docs" / f"low-nul-{encoding}.md"
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_bytes(body.encode(encoding))
    violations = scan_file(planted, root=tmp_path)
    assert any("codex" in violation for violation in violations), (encoding, violations)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_low_nul_ratio_wide_body_cannot_hide_cjk(tmp_path: Path, encoding: str) -> None:
    body = "\u666e\u901a\u6587\u672c" * 100 + "\n内部样例文本，仅用于规则测试\n"
    planted = tmp_path / "docs" / f"low-nul-cjk-{encoding}.md"
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_bytes(body.encode(encoding))
    violations = scan_file(planted, root=tmp_path)
    assert any("CJK text" in violation for violation in violations), (encoding, violations)


def test_harmless_sparse_nul_and_small_binaries_stay_clean(tmp_path: Path) -> None:
    """The never-skip rule must not turn incidental NULs or small binaries into findings."""
    docs = tmp_path / "docs"
    docs.mkdir()
    bodies: list[bytes] = []
    for index in range(130):
        data = (f"harmless line {index} " + "x" * index).encode("ascii")
        position = len(data) // 2
        bodies.append(data[:position] + b"\x00" + data[position:])
    fixed_binaries = [bytes(range(256)), b"\x89PNG\r\n\x1a\n" + bytes(range(64))]
    for binary in fixed_binaries:
        for index in range(65):
            bodies.append(binary + bytes(((index * 37 + offset * 11) % 256) for offset in range(24)))
    assert len(bodies) == 260

    for index, body in enumerate(bodies):
        planted = docs / f"harmless-{index}.dat"
        planted.write_bytes(body)
        violations = scan_file(planted, root=tmp_path)
        assert violations == [], (index, violations)


def test_line_exemptions_are_narrow(tmp_path: Path) -> None:
    """An exempt audit line is skipped, but planting the marker elsewhere in the file is caught."""
    ci = tmp_path / ".github" / "workflows" / "ci.yml"
    ci.parent.mkdir(parents=True)
    ci.write_text(
        "job:\n"
        "  run: |\n"
        "    if git ls-files | grep -E '^(\\.agent-local/|_scratch/)' ; then exit 1; fi\n"
        "    echo ok\n",
        encoding="utf-8",
    )
    assert scan_file(ci, root=tmp_path) == [], "the audit line itself must stay exempt"
    ci.write_text(
        "job:\n"
        "  run: |\n"
        "    if git ls-files | grep -E '^(\\.agent-local/|_scratch/)' ; then exit 1; fi\n"
        "    echo .agent-local is here now\n",
        encoding="utf-8",
    )
    violations = scan_file(ci, root=tmp_path)
    assert any("forbidden marker '.agent-local'" in violation for violation in violations)


def test_planted_marker_in_a_scanned_file_is_reported(tmp_path: Path) -> None:
    planted = tmp_path / "planted.md"
    planted.write_text("harmless\nthis mentions taskpack and codex\n", encoding="utf-8")
    violations = scan_files([planted])
    assert len(violations) >= 2
    assert "taskpack" in "\n".join(violations)
    assert "codex" in "\n".join(violations)


def test_scanner_does_not_flag_public_contract_names() -> None:
    """CamDeck, AgentLoop and go2rtc are named in the public contract, so they are allowed."""
    assert scan_hard_markers("CamDeck consumes AgentLoop tasks for go2rtc footage") == []


def test_handoff_is_only_forbidden_in_the_internal_spelling() -> None:
    """``hand-off`` is public terminology; the internal ``HANDOFF`` document name is not."""
    assert scan_hard_markers("the hand-off directory holds the task files") == []
    assert scan_hard_markers("HANDOFF notes for the next session") != []


def test_tasks_json_marker_is_case_sensitive() -> None:
    """The internal ``TASKS.json`` is forbidden; the lower-case export artefact is public."""
    assert scan_hard_markers("write the export to tasks.json") == []
    assert scan_hard_markers("the internal TASKS.json lists the work") != []


# --------------------------------------------------------------------------
# the scanners must be able to fail: internal labels
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "label",
    ["U00", "U09", "U10", "U07-F1", "U05-R1-F2", "U05R2-F1", "U05R7-F2", "SCAN-R1-F4", "review round 3"],
)
def test_scanner_detects_internal_task_labels(label: str) -> None:
    findings = scan_labels(f"first line\nthe {label} label survived\nlast line")
    assert findings == [(2, label)], f"the label scanner does not detect {label!r} exactly"


def test_label_scanner_ignores_ordinary_text() -> None:
    assert scan_labels("upstream v1.0.0rc1 ships contracts/issue-task/v1") == []
    assert scan_labels("lowercase u05 is not an internal task id") == []
    assert scan_labels("a U-shaped curve and a v2.0.0 release") == []


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("README.md", True),
        ("CHANGELOG.md", True),
        ("AGENTS.md", True),
        ("docs/architecture.md", True),
        ("examples/tools.lock.toml", True),
        (".github/workflows/watch.yml", True),
        ("src/upstream_sync/taskgen.py", False),
        ("tests/test_taskgen.py", False),
        ("tools/pins.py", False),
    ],
)
def test_public_facing_classification(label: str, expected: bool) -> None:
    assert is_public_facing(label) is expected


def test_planted_label_in_a_public_facing_file_is_reported(tmp_path: Path) -> None:
    """The integration point, not just the regex: a planted id under docs/ must fail the scan."""
    planted = tmp_path / "docs" / "planted.md"
    planted.parent.mkdir()
    planted.write_text("harmless prose\nsee (U09) for the changelog entry\n", encoding="utf-8")
    violations = scan_file(planted, root=tmp_path)
    assert any("forbidden internal label" in violation and "U09" in violation for violation in violations)


def test_label_in_a_public_facing_file_name_is_reported(tmp_path: Path) -> None:
    planted = tmp_path / "docs" / "U09-notes.md"
    planted.parent.mkdir()
    planted.write_text("harmless\n", encoding="utf-8")
    violations = scan_file(planted, root=tmp_path)
    assert any("file name" in violation for violation in violations)


def test_label_rule_does_not_apply_to_source_or_test_files(tmp_path: Path) -> None:
    """``(task U05)`` is allowed in code; it is only forbidden in public-facing prose."""
    planted = tmp_path / "src" / "module.py"
    planted.parent.mkdir()
    planted.write_text('"""Module (task U05)."""\n', encoding="utf-8")
    assert scan_files([planted], root=tmp_path) == []

    test_module = tmp_path / "tests" / "test_module.py"
    test_module.parent.mkdir()
    test_module.write_text('"""Regression (U05-R1-F1)."""\n', encoding="utf-8")
    assert scan_files([test_module], root=tmp_path) == []


# --------------------------------------------------------------------------
# the scanners must be able to fail: CJK and dangling references
# --------------------------------------------------------------------------
def test_cjk_rule_allows_protocol_section_names_only() -> None:
    assert scan_cjk("identity is frozen (PROTOCOL.md §幂等键).") == []
    assert scan_cjk("the claim rules (PROTOCOL.md §Claim 与证据) apply") == []
    findings = scan_cjk("synthetic example: 内部样例文本，仅用于规则测试")
    assert findings and "内部样例文本" in findings[0][1]


def test_protocol_citation_sections_must_be_real_headings() -> None:
    sections = protocol_sections()
    assert "幂等键" in sections and "Claim 与证据" in sections
    assert scan_protocol_citations("see PROTOCOL.md §幂等键 and PROTOCOL.md §Claim 与证据") == []
    findings = scan_protocol_citations("see PROTOCOL.md §不存在的章节")
    assert findings and "不存在的章节" in findings[0][1]
    # An invalid citation does not mask its CJK: the same text is a CJK finding too.
    assert scan_cjk("see PROTOCOL.md §不存在的章节")


def test_invalid_protocol_citation_in_a_public_file_is_reported(tmp_path: Path) -> None:
    planted = tmp_path / "docs" / "citation.md"
    planted.parent.mkdir()
    planted.write_text("see PROTOCOL.md §不存在的章节\n", encoding="utf-8")
    violations = scan_file(planted, root=tmp_path)
    assert any("not a heading" in violation and "不存在的章节" in violation for violation in violations)


def test_cjk_rule_is_enforced_on_public_files_and_exempt_for_tests(tmp_path: Path) -> None:
    public = tmp_path / "docs" / "quoted.md"
    public.parent.mkdir()
    public.write_text("synthetic example: 内部样例文本，仅用于规则测试\n", encoding="utf-8")
    assert any("CJK text" in violation for violation in scan_file(public, root=tmp_path))

    test_file = tmp_path / "tests" / "test_utf8.py"
    test_file.parent.mkdir()
    test_file.write_text('NAME = "测试-Ünïcode"\n', encoding="utf-8")
    assert scan_file(test_file, root=tmp_path) == []


def test_dangling_document_reference_is_reported(tmp_path: Path) -> None:
    planted = tmp_path / "docs" / "dead.md"
    planted.parent.mkdir()
    planted.write_text("see [the design](missing-document.md) and docs/design.md\n", encoding="utf-8")
    (tmp_path / "docs" / "design.md").write_text("# design\n", encoding="utf-8")
    violations = scan_file(planted, root=tmp_path)
    assert any("missing-document.md" in violation for violation in violations)
    assert not any("docs/design.md" in violation for violation in violations)


def test_dangling_rule_resolves_basename_unique_and_relative_paths() -> None:
    tracked = {"docs/design.md", "contracts/issue-task/v1/PROTOCOL.md", "README.md"}
    assert dangling_references("read docs/design.md", "README.md", tracked) == []
    assert dangling_references("read design.md", "docs/design.md", tracked) == []
    assert dangling_references("read PROTOCOL.md", "docs/design.md", tracked) == []
    assert dangling_references("read ../contracts/issue-task/v1/PROTOCOL.md", "docs/design.md", tracked) == []
    assert dangling_references("read docs/nope.md", "README.md", tracked) == [(1, "docs/nope.md")]


def test_dangling_rule_sees_relative_absolute_and_uppercase_forms() -> None:
    """``./x.md``, ``/x.md`` and ``FOO.MD`` are references too, so a dead one must be reported."""
    tracked = {"docs/design.md"}
    assert dangling_references("read ./docs/design.md", "README.md", tracked) == []
    assert dangling_references("read /docs/design.md", "README.md", tracked) == []
    assert dangling_references("read DOCS/DESIGN.md", "README.md", tracked) == []
    assert dangling_references("read ./missing.md", "README.md", tracked) == [(1, "./missing.md")]
    assert dangling_references("read /missing.md", "README.md", tracked) == [(1, "/missing.md")]
    assert dangling_references("read MISSING.MD", "README.md", tracked) == [(1, "MISSING.MD")]


def test_urls_are_not_treated_as_document_references() -> None:
    assert dangling_references("see https://example.com/docs/missing.md", "README.md", set()) == []
