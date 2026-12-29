#!/usr/bin/env python3
"""Public repository hygiene, markdown single-line, workflow security, and schema checks."""

import gzip
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PATTERNS = (
    ("macOS home path", re.compile(r"/" + "Users" + r"/")),
    ("Linux home path", re.compile(r"/" + "home" + r"/[a-z0-9_.-]+/")),
    ("Windows home path", re.compile(r"C:\\\\" + "Users" + r"\\\\", re.IGNORECASE)),
    ("internal task ID", re.compile(r"\b" + "TASK" + r"-\d+\b", re.IGNORECASE)),
    ("internal decision ID", re.compile(r"\b" + "decision" + r"-\d+\b", re.IGNORECASE)),
    ("internal finding ID", re.compile(r"\b" + "finding" + r"-\d+\b", re.IGNORECASE)),
    ("internal card ID", re.compile(r"\b" + "q-" + r"[a-z0-9]{6}\b")),
    ("private workspace path", re.compile(r"local/\x68\x75\x62\x33\x64")),
    ("private ledger path", re.compile(r"\b\x62\x61\x63\x6b\x6c\x6f\x67/")),
    ("internal design jargon", re.compile(r"\b(?:Way [A-E]|way_[a-e])\b")),
)

BINARY_ARTIFACT_SUFFIXES = frozenset({".z", ".gz", ".sig", ".kgbd"})
BLOCK_SCALAR_MARKERS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})
PINNED_ACTION_RE = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$"
)
LOCAL_WORKFLOW_RE = re.compile(r"^\./\.github/workflows/[A-Za-z0-9_.-]+\.yml$")
KEY_CHAR_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PYTHON_HEREDOC_RE = re.compile(r"\bpython3\b[^\n]*<<(?P<dash>-?)\s*(?:'(?P<sq>[A-Za-z0-9_]+)'|\"(?P<dq>[A-Za-z0-9_]+)\"|(?P<bare>[A-Za-z0-9_]+))\s*$")


class YamlSyntaxError(ValueError):
    """Raised when a GitHub Actions workflow YAML document is malformed."""


def _clean_inline(text: str, ctx: str, lineno: int) -> str:
    """Strip an unquoted trailing comment while enforcing balanced quotes and flow brackets."""
    in_single = False
    in_double = False
    brackets: list[str] = []
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace()):
            break
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch in "[{":
            brackets.append("]" if ch == "[" else "}")
        elif ch in "]}":
            if not brackets or brackets[-1] != ch:
                raise YamlSyntaxError(f"{ctx}:{lineno}: unbalanced closing {ch!r}")
            brackets.pop()
        out.append(ch)
        i += 1

    if in_single or in_double:
        raise YamlSyntaxError(f"{ctx}:{lineno}: unterminated quoted string")
    if brackets:
        raise YamlSyntaxError(f"{ctx}:{lineno}: unclosed bracket expecting {brackets[-1]!r}")
    return "".join(out).strip()


def _unquote_scalar(val: str) -> str:
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return val


def _parse_inline_value(val: str, ctx: str, lineno: int):
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[str] = []
        buf: list[str] = []
        in_single = False
        in_double = False
        for ch in inner:
            if ch == "'" and not in_double:
                in_single = not in_single
                buf.append(ch)
            elif ch == '"' and not in_single:
                in_double = not in_double
                buf.append(ch)
            elif ch == "," and not in_single and not in_double:
                piece = "".join(buf).strip()
                if not piece:
                    raise YamlSyntaxError(f"{ctx}:{lineno}: empty flow list entry")
                items.append(_unquote_scalar(piece))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if not tail:
            raise YamlSyntaxError(f"{ctx}:{lineno}: trailing comma in flow list")
        items.append(_unquote_scalar(tail))
        return items
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        mapping: dict[str, str] = {}
        for part in inner.split(","):
            if ":" not in part:
                raise YamlSyntaxError(f"{ctx}:{lineno}: malformed flow mapping entry {part!r}")
            k_raw, v_raw = part.split(":", 1)
            k = _unquote_scalar(k_raw.strip())
            if not k or k in mapping:
                raise YamlSyntaxError(f"{ctx}:{lineno}: invalid or duplicate flow key {k!r}")
            mapping[k] = _unquote_scalar(v_raw.strip())
        return mapping
    return _unquote_scalar(val)


def _split_mapping_entry(text: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == ":"
            and not in_single
            and not in_double
            and (idx + 1 == len(text) or text[idx + 1].isspace())
        ):
            raw_key = text[:idx].strip()
            key = _unquote_scalar(raw_key)
            if raw_key and (raw_key[0] in "'\"" or KEY_CHAR_RE.match(key)):
                return key, text[idx + 1 :].strip()
            return None
    return None


def _leading_spaces(line: str, ctx: str, lineno: int) -> int:
    count = 0
    for ch in line:
        if ch == " ":
            count += 1
        elif ch == "\t":
            raise YamlSyntaxError(f"{ctx}:{lineno}: tab indentation is forbidden in YAML")
        else:
            break
    return count


def _skip_ignorable(lines: list[str], pos: int, ctx: str) -> int:
    while pos < len(lines):
        raw = lines[pos]
        if raw.strip() == "":
            pos += 1
            continue
        _leading_spaces(raw, ctx, pos + 1)
        if raw.lstrip(" ").startswith("#"):
            pos += 1
            continue
        break
    return pos


def _collect_block_scalar(lines: list[str], pos: int, parent_indent: int, ctx: str, start_line: int) -> tuple[str, int]:
    body: list[str] = []
    content_indent: int | None = None
    while pos < len(lines):
        raw = lines[pos]
        if raw.strip() == "":
            body.append("")
            pos += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent <= parent_indent:
            break
        if content_indent is None:
            content_indent = indent
        body.append(raw[min(indent, content_indent) :])
        pos += 1
    while body and body[-1] == "":
        body.pop()
    if content_indent is None:
        raise YamlSyntaxError(f"{ctx}:{start_line}: empty block scalar")
    return "\n".join(body) + "\n", pos


def _parse_block(lines: list[str], pos: int, min_indent: int, ctx: str):
    pos = _skip_ignorable(lines, pos, ctx)
    if pos >= len(lines):
        return None, pos
    first_indent = _leading_spaces(lines[pos], ctx, pos + 1)
    if first_indent < min_indent:
        return None, pos
    first_stripped = lines[pos][first_indent:]
    if first_stripped == "-" or first_stripped.startswith("- "):
        return _parse_sequence(lines, pos, first_indent, ctx)
    return _parse_mapping(lines, pos, first_indent, ctx)


def _parse_mapping_value(
    lines: list[str],
    next_pos: int,
    parent_indent: int,
    val_raw: str,
    ctx: str,
    lineno: int,
):
    cleaned = _clean_inline(val_raw, ctx, lineno)
    if cleaned in BLOCK_SCALAR_MARKERS:
        return _collect_block_scalar(lines, next_pos, parent_indent, ctx, lineno)
    if cleaned == "":
        peek = _skip_ignorable(lines, next_pos, ctx)
        if peek >= len(lines):
            return None, peek
        peek_indent = _leading_spaces(lines[peek], ctx, peek + 1)
        if peek_indent <= parent_indent:
            return None, peek
        return _parse_block(lines, peek, parent_indent + 1, ctx)
    return _parse_inline_value(cleaned, ctx, lineno), next_pos


def _parse_mapping(lines: list[str], pos: int, block_indent: int, ctx: str) -> tuple[dict, int]:
    result: dict = {}
    while True:
        pos = _skip_ignorable(lines, pos, ctx)
        if pos >= len(lines):
            break
        indent = _leading_spaces(lines[pos], ctx, pos + 1)
        if indent < block_indent:
            break
        if indent > block_indent:
            raise YamlSyntaxError(f"{ctx}:{pos + 1}: unexpected indentation ({indent} > {block_indent})")
        stripped = lines[pos][indent:]
        pair = _split_mapping_entry(stripped)
        if pair is None:
            raise YamlSyntaxError(f"{ctx}:{pos + 1}: invalid YAML mapping line {stripped!r}")
        key, val_raw = pair
        if key in result:
            raise YamlSyntaxError(f"{ctx}:{pos + 1}: duplicate mapping key {key!r}")
        val, pos = _parse_mapping_value(lines, pos + 1, block_indent, val_raw, ctx, pos + 1)
        result[key] = val
    return result, pos


def _parse_sequence(lines: list[str], pos: int, block_indent: int, ctx: str) -> tuple[list, int]:
    items: list = []
    while True:
        pos = _skip_ignorable(lines, pos, ctx)
        if pos >= len(lines):
            break
        indent = _leading_spaces(lines[pos], ctx, pos + 1)
        if indent < block_indent:
            break
        if indent > block_indent:
            raise YamlSyntaxError(f"{ctx}:{pos + 1}: unexpected indentation ({indent} > {block_indent})")
        stripped = lines[pos][indent:]
        if not (stripped == "-" or stripped.startswith("- ")):
            raise YamlSyntaxError(f"{ctx}:{pos + 1}: expected sequence item '-'")
        lineno = pos + 1
        rest = stripped[2:] if stripped.startswith("- ") else ""
        cleaned = _clean_inline(rest, ctx, lineno)
        if cleaned == "":
            val, pos = _parse_block(lines, pos + 1, block_indent + 1, ctx)
            items.append(val)
            continue
        if cleaned in BLOCK_SCALAR_MARKERS:
            val, pos = _collect_block_scalar(lines, pos + 1, block_indent, ctx, lineno)
            items.append(val)
            continue
        pair = _split_mapping_entry(rest)
        if pair is not None:
            key, val_raw = pair
            item_indent = block_indent + 2
            val, pos = _parse_mapping_value(lines, pos + 1, block_indent, val_raw, ctx, lineno)
            entry = {key: val}
            while True:
                pos = _skip_ignorable(lines, pos, ctx)
                if pos >= len(lines):
                    break
                cur_indent = _leading_spaces(lines[pos], ctx, pos + 1)
                if cur_indent < item_indent:
                    break
                if cur_indent > item_indent:
                    raise YamlSyntaxError(f"{ctx}:{pos + 1}: unexpected indentation ({cur_indent} > {item_indent})")
                sub_pair = _split_mapping_entry(lines[pos][cur_indent:])
                if sub_pair is None:
                    raise YamlSyntaxError(f"{ctx}:{pos + 1}: invalid mapping entry inside sequence item")
                sub_k, sub_v_raw = sub_pair
                if sub_k in entry:
                    raise YamlSyntaxError(f"{ctx}:{pos + 1}: duplicate mapping key {sub_k!r}")
                sub_v, pos = _parse_mapping_value(lines, pos + 1, item_indent, sub_v_raw, ctx, pos + 1)
                entry[sub_k] = sub_v
            items.append(entry)
            continue
        items.append(_parse_inline_value(cleaned, ctx, lineno))
        pos += 1
    return items, pos


def parse_workflow_yaml(text: str, ctx: str = "workflow.yml") -> dict:
    """Parse and strictly validate a GitHub Actions workflow YAML without external dependencies."""
    if "\r" in text:
        raise YamlSyntaxError(f"{ctx}: CR byte forbidden (LF-only required)")
    lines = text.split("\n")
    doc, pos = _parse_block(lines, 0, 0, ctx)
    pos = _skip_ignorable(lines, pos, ctx)
    if pos != len(lines):
        raise YamlSyntaxError(f"{ctx}:{pos + 1}: trailing unparsed YAML content")
    if not isinstance(doc, dict) or not doc:
        raise YamlSyntaxError(f"{ctx}: workflow root must be a non-empty YAML mapping")

    if importlib.util.find_spec("yaml") is not None:
        import yaml  # type: ignore[import-not-found]

        loaded = yaml.safe_load(text)
        if not isinstance(loaded, dict):
            raise YamlSyntaxError(f"{ctx}: PyYAML safe_load did not return a mapping")
    return doc


def audit_workflow_text(text: str, ctx: str, *, root: Path = ROOT) -> list[str]:
    """Audit one workflow file for YAML validity, action pinning, permissions, signing, and hygiene."""
    errors: list[str] = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in FORBIDDEN_PATTERNS:
            if pattern.search(line):
                errors.append(f"{ctx}:{lineno}: {label}")

    try:
        doc = parse_workflow_yaml(text, ctx)
    except YamlSyntaxError as err:
        return [*errors, str(err)]

    for req_key in ("name", "on", "permissions", "jobs"):
        if req_key not in doc:
            errors.append(f"{ctx}: missing required top-level key {req_key!r}")

    top_perms = doc.get("permissions")
    if top_perms != {"contents": "read"}:
        errors.append(f"{ctx}: top-level permissions must be exactly contents: read (got {top_perms!r})")

    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        errors.append(f"{ctx}: jobs must be a non-empty mapping")
        return errors

    for job_name, job_def in jobs.items():
        if not isinstance(job_def, dict):
            errors.append(f"{ctx}: job {job_name!r} must be a mapping")
            continue

        job_uses = job_def.get("uses")
        if job_uses is not None:
            if not isinstance(job_uses, str):
                errors.append(f"{ctx}: job {job_name!r} uses must be a string")
            elif job_uses.startswith("./"):
                if not LOCAL_WORKFLOW_RE.match(job_uses):
                    errors.append(f"{ctx}: job {job_name!r} invalid local workflow path {job_uses!r}")
                elif not (root / job_uses[2:]).is_file():
                    errors.append(f"{ctx}: job {job_name!r} references missing workflow {job_uses!r}")
            elif not PINNED_ACTION_RE.match(job_uses):
                errors.append(f"{ctx}: job {job_name!r} uses unpinned action {job_uses!r}")
            continue

        if not job_def.get("runs-on"):
            errors.append(f"{ctx}: job {job_name!r} missing runs-on")
        steps = job_def.get("steps")
        if not isinstance(steps, list) or not steps:
            errors.append(f"{ctx}: job {job_name!r} missing steps")
            continue

        job_runs: list[str] = []

        for idx, step in enumerate(steps, start=1):
            if not isinstance(step, dict):
                errors.append(f"{ctx}: job {job_name!r} step #{idx} must be a mapping")
                continue
            step_uses = step.get("uses")
            if step_uses is not None:
                if not isinstance(step_uses, str) or not PINNED_ACTION_RE.match(step_uses):
                    errors.append(f"{ctx}: job {job_name!r} step #{idx} uses unpinned action {step_uses!r}")
                elif step_uses.startswith("actions/checkout@"):
                    step_with = step.get("with")
                    persist = step_with.get("persist-credentials") if isinstance(step_with, dict) else None
                    if str(persist).lower() != "false":
                        errors.append(
                            f"{ctx}: job {job_name!r} checkout step #{idx} must set persist-credentials: false"
                        )
            run_script = step.get("run")
            if isinstance(run_script, str):
                if "${{" in run_script:
                    errors.append(
                        f"{ctx}: job {job_name!r} step #{idx} interpolates expressions inside run (pass via env)"
                    )
                bash_check = subprocess.run(
                    ["bash", "-n"],
                    input=run_script,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                if bash_check.returncode != 0:
                    errors.append(
                        f"{ctx}: job {job_name!r} step #{idx} invalid bash syntax: {bash_check.stderr.strip()}"
                    )
                for marker, py_body, err in _extract_python_heredocs(run_script):
                    if err is not None:
                        errors.append(f"{ctx}: job {job_name!r} step #{idx} heredoc {marker!r}: {err}")
                        continue
                    try:
                        compile(py_body, f"{ctx}:{job_name}:step#{idx}:{marker}", "exec")
                    except SyntaxError as syn_err:
                        errors.append(
                            f"{ctx}: job {job_name!r} step #{idx} invalid inline Python in {marker!r}: {syn_err}"
                        )
                job_runs.append(run_script)

        joined_runs = "\n".join(job_runs)
        if "openssl pkeyutl -sign" in joined_runs and not re.search(
            r"openssl\s+pkeyutl\s+-verify\b[^\n]*-pubin\s+-inkey\s+store\.pub\b", joined_runs
        ):
            errors.append(
                f"{ctx}: signing job {job_name!r} must verify signatures with 'openssl pkeyutl -verify -pubin -inkey store.pub'"
            )
        if "python3 -m pip install" in joined_runs:
            errors.append(f"{ctx}: job {job_name!r} must not invoke bare 'python3 -m pip install' outside a venv")
        if "bash tests/run.sh" in joined_runs and (
            "python3 -m venv" not in joined_runs
            or not re.search(r"/bin/pip\S*\s+install\b[^\n]*\bruff==\d+\.\d+\.\d+", joined_runs)
        ):
            errors.append(f"{ctx}: job {job_name!r} runs tests/run.sh without installing pinned ruff in a venv")

    return errors


def _extract_python_heredocs(script: str) -> list[tuple[str, str, str | None]]:
    """Extract every `python3 ... <<'MARKER'` heredoc verbatim as bash passes it to Python."""
    lines = script.splitlines()
    found: list[tuple[str, str, str | None]] = []
    idx = 0
    while idx < len(lines):
        match = PYTHON_HEREDOC_RE.search(lines[idx])
        if not match:
            idx += 1
            continue
        marker = match.group("sq") or match.group("dq") or match.group("bare")
        assert marker is not None
        if match.group("dash") == "-":
            found.append((marker, "", "tab-stripping '<<-' heredoc is forbidden in YAML workflows"))
            idx += 1
            continue
        body: list[str] = []
        idx += 1
        terminated = False
        while idx < len(lines):
            if lines[idx] == marker:
                terminated = True
                idx += 1
                break
            body.append(lines[idx])
            idx += 1
        if not terminated:
            found.append((marker, "", f"unterminated heredoc (terminator {marker!r} must be at column 0)"))
        else:
            found.append((marker, "\n".join(body) + "\n", None))
    return found


def extract_heredoc_python(script: str, marker: str) -> str:
    """Extract `<<'<marker>' ... <marker>` verbatim (zero indent stripping; column-0 terminator)."""
    lines = script.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if f"<<'{marker}'" in line:
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"heredoc marker {marker!r} not found")
    out: list[str] = []
    for line in lines[start:]:
        if line == marker:
            return "\n".join(out) + "\n"
        out.append(line)
    raise AssertionError(f"unterminated heredoc marker {marker!r} (must appear at column 0)")


def tracked_files(root: Path = ROOT) -> list[Path]:
    res = subprocess.run(
        ["git", "-C", str(root), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    )
    deleted_res = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--deleted"],
        capture_output=True,
        text=True,
        check=True,
    )
    deleted = {line for line in deleted_res.stdout.splitlines() if line}
    return [root / line for line in res.stdout.splitlines() if line and line not in deleted]


def scan_private_hygiene(root: Path = ROOT) -> list[str]:
    hits: list[str] = []
    for path in tracked_files(root):
        if path.name == "LICENSE" or path.suffix in BINARY_ARTIFACT_SUFFIXES or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in FORBIDDEN_PATTERNS:
                if pattern.search(line):
                    hits.append(f"{rel}:{lineno}: {label}")
    return hits


class TestRepositoryHygiene(unittest.TestCase):
    def test_license_is_gpl3(self):
        lic = ROOT / "LICENSE"
        self.assertTrue(lic.is_file())
        self.assertEqual(lic.stat().st_size, 35_149)

    def test_no_private_paths_names_or_internal_ids(self):
        hits = scan_private_hygiene(ROOT)
        self.assertEqual(hits, [], msg="Public hygiene violations:\n" + "\n".join(hits))

    def test_hygiene_scan_handles_unstaged_deleted_tracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], env=env, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Sample Builder"], env=env, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "builder@example.org"], env=env, check=True)
            legacy = repo / "desc" / "legacy" / "manifest.tsv"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("shard\traw_bytes\tz_bytes\tkeys\ttexts\tsha256\n", encoding="utf-8")
            (repo / "keep.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=env, check=True)

            shutil.rmtree(repo / "desc")
            self.assertEqual(scan_private_hygiene(repo), [])

    def test_markdown_paragraphs_and_lists_are_single_line(self):
        violations = []
        for path in tracked_files():
            if path.suffix != ".md":
                continue
            rel = path.relative_to(ROOT).as_posix()
            in_fence = False
            prev_kind = "blank"
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("```"):
                    in_fence = not in_fence
                    prev_kind = "fence"
                    continue
                if in_fence:
                    continue
                if not stripped:
                    prev_kind = "blank"
                    continue
                if stripped.startswith("#"):
                    prev_kind = "heading"
                    continue
                if stripped.startswith("|"):
                    prev_kind = "table"
                    continue
                if re.match(r"^(?:[-*]|\d+\.)\s+", stripped):
                    prev_kind = "list"
                    continue
                # Plain text line immediately following prose or a list item indicates hard wrapping.
                if prev_kind in ("prose", "list"):
                    violations.append(f"{rel}:{lineno}: hard-wrapped line after {prev_kind}")
                prev_kind = "prose"
        self.assertEqual(violations, [], msg="Markdown single-line violations:\n" + "\n".join(violations))

    def test_committed_headers_match_schemas(self):
        cat_first = (ROOT / "collections" / "catalog.tsv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(
            cat_first,
            "id\tplatform\tcategory\ttitle\tcreator\tsource_url\texpected_count\tstatus",
        )
        exc_first = (ROOT / "audit" / "excluded_fakeouts.tsv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(
            exc_first,
            "collection_id\tsource_url\tplatform\tfakeout_key\tfakeout_name\tslot_rank\tfakeout_ts\treason",
        )

    def test_all_workflows_pass_security_pinning_yaml_and_hygiene_checks(self):
        wf_dir = ROOT / ".github" / "workflows"
        self.assertTrue(wf_dir.is_dir(), ".github/workflows directory missing")
        self.assertEqual(list(wf_dir.glob("*.yaml")), [], "use .yml extension for all workflows")

        workflows = sorted(wf_dir.glob("*.yml"))
        names = [path.name for path in workflows]
        self.assertIn("test.yml", names)
        self.assertIn("update.yml", names)

        all_errors: list[str] = []
        parsed: dict[str, dict] = {}
        for wf in workflows:
            rel = wf.relative_to(ROOT).as_posix()
            text = wf.read_text(encoding="utf-8")
            all_errors.extend(audit_workflow_text(text, rel))
            parsed[wf.name] = parse_workflow_yaml(text, rel)
        self.assertEqual(all_errors, [], msg="Workflow audit failures:\n" + "\n".join(all_errors))

        # Verify update.yml job isolation, signing, verification, and dry-run controls.
        upd = parsed["update.yml"]
        self.assertIsInstance(upd.get("concurrency"), dict)
        self.assertEqual(str(upd["concurrency"].get("cancel-in-progress")).lower(), "false")
        on_cfg = upd["on"]
        self.assertIn("schedule", on_cfg)
        self.assertIn("workflow_dispatch", on_cfg)
        publish_input = on_cfg["workflow_dispatch"]["inputs"]["publish"]
        self.assertEqual(publish_input.get("type"), "boolean")
        self.assertEqual(str(publish_input.get("default")).lower(), "false")

        jobs = upd["jobs"]
        self.assertEqual(jobs["test"].get("uses"), "./.github/workflows/test.yml")
        self.assertEqual(jobs["build"].get("permissions"), {"contents": "read"})
        self.assertEqual(jobs["build"].get("outputs"), {"changed": "${{ steps.build.outputs.changed }}"})
        self.assertEqual(jobs["sign"].get("environment"), "release")
        self.assertEqual(jobs["sign"].get("permissions"), {"contents": "read"})
        self.assertEqual(jobs["publish"].get("permissions"), {"contents": "write"})
        self.assertEqual(jobs["publish"].get("needs"), ["build", "sign"])

        # sign and publish must require refs/heads/main and changed == 'true'.
        for job_name in ("sign", "publish"):
            cond = str(jobs[job_name].get("if", ""))
            self.assertIn("github.ref == 'refs/heads/main'", cond, msg=f"{job_name} missing main-branch guard")
            self.assertIn(
                "needs.build.outputs.changed == 'true'",
                cond,
                msg=f"{job_name} missing no-op changed guard",
            )

        # sign must sparse-checkout ONLY /store.pub with persist-credentials: false.
        sign_checkouts = [
            st for st in jobs["sign"]["steps"] if str(st.get("uses", "")).startswith("actions/checkout@")
        ]
        self.assertEqual(len(sign_checkouts), 1)
        sign_with = sign_checkouts[0].get("with") or {}
        self.assertEqual(str(sign_with.get("persist-credentials")).lower(), "false")
        self.assertEqual(sign_with.get("sparse-checkout"), "/store.pub")
        self.assertEqual(str(sign_with.get("sparse-checkout-cone-mode")).lower(), "false")

        sign_runs = "\n".join(st["run"] for st in jobs["sign"]["steps"] if isinstance(st.get("run"), str))
        self.assertIn("STORE_SIGNING_KEY", str(jobs["sign"]["steps"]))
        self.assertIn("PY_SIGN_VALIDATE", sign_runs)
        self.assertIn("store.pub", sign_runs)
        self.assertIn(
            'openssl pkeyutl -sign -inkey "$key" -rawin -in out/store.index.tsv -out "$sig_part"',
            sign_runs,
        )
        self.assertIn(
            'openssl pkeyutl -sign -inkey "$key" -rawin -in out/store.index.v2.tsv -out "$sig_v2_part"',
            sign_runs,
        )
        self.assertIn(
            'openssl pkeyutl -verify -pubin -inkey store.pub -rawin -in out/store.index.tsv -sigfile "$sig_part"',
            sign_runs,
        )
        self.assertIn(
            'openssl pkeyutl -verify -pubin -inkey store.pub -rawin -in out/store.index.v2.tsv -sigfile "$sig_v2_part"',
            sign_runs,
        )
        self.assertIn('test "$(wc -c < "$sig_part")" -eq 64', sign_runs)
        self.assertIn('test "$(wc -c < "$sig_v2_part")" -eq 64', sign_runs)

        # publish must use persist-credentials: false, skip pip install, verify out/ strictly,
        # stage before tests/test_hygiene.py, and scope github.token exclusively to the final push step.
        pub_steps = jobs["publish"]["steps"]
        pub_checkouts = [st for st in pub_steps if str(st.get("uses", "")).startswith("actions/checkout@")]
        self.assertEqual(len(pub_checkouts), 1)
        pub_with = pub_checkouts[0].get("with") or {}
        self.assertEqual(str(pub_with.get("persist-credentials")).lower(), "false")

        token_steps = [
            idx
            for idx, st in enumerate(pub_steps)
            if "github.token" in str(st.get("env", "")) or "GITHUB_TOKEN" in str(st.get("env", ""))
        ]
        self.assertEqual(token_steps, [len(pub_steps) - 1], "github.token must only be passed to final push step")

        pub_runs = "\n".join(st["run"] for st in pub_steps if isinstance(st.get("run"), str))
        self.assertRegex(pub_runs, r"openssl\s+pkeyutl\s+-verify\b[^\n]*-pubin\s+-inkey\s+store\.pub\b")
        self.assertIn("PY_VERIFY_BUNDLE", pub_runs)
        self.assertNotIn("pip install", pub_runs)
        stage_cmd = (
            "git add -A -- desc shots ranks/v2 collections.tsv.gz discovery.hub.tsv.gz "
            "store.index.tsv store.index.tsv.sig store.index.v2.tsv store.index.v2.tsv.sig"
        )
        self.assertIn(stage_cmd, pub_runs)
        self.assertIn("test_hygiene.py", pub_runs)
        self.assertIn('python3 -I -B "tests/$suite"', pub_runs)
        self.assertLess(
            pub_runs.index(stage_cmd),
            pub_runs.index("test_hygiene.py"),
            "publish must stage changes before running test_hygiene.py",
        )
        self.assertIn("GIT_CONFIG_COUNT=1", pub_runs)
        self.assertIn("http.https://github.com/.extraheader", pub_runs)
        self.assertIn("github-actions[bot]", pub_runs)

        # build must pin upstream table.pub fingerprints, harden git and curl, avoid unzip -p,
        # and invoke all v1 and v2 builders.
        build_runs = "\n".join(st["run"] for st in jobs["build"]["steps"] if isinstance(st.get("run"), str))
        self.assertIn("a3347aed64aa5d051fee6520345872684f2b8a0690cc07987092feb32ab6a256", build_runs)
        self.assertIn("927747891373c22b4ab3ba764554bd97dc6270d03c35a121858248b64769bf55", build_runs)
        self.assertIn("-c core.symlinks=false", build_runs)
        self.assertIn("-c protocol.allow=never", build_runs)
        self.assertIn("-c protocol.https.allow=always", build_runs)
        self.assertIn("--proto '=https' --proto-redir '=https'", build_runs)
        self.assertIn("--max-filesize", build_runs)
        self.assertNotIn("unzip -p", build_runs)
        self.assertNotIn('if [ -f "$work/retro-games-info/tables/ranks.index.tsv" ]', build_runs)
        self.assertIn("ranks.index.tsv.sig", build_runs)
        self.assertIn("PY_RETRO", build_runs)
        self.assertIn("PY_GAMETDB", build_runs)
        for script in (
            "scripts/prepare_3dsdb.py",
            "scripts/build_shards.py",
            "scripts/build_desc_pack.py",
            "scripts/build_collections.py",
            "scripts/build_ranks_v2.py",
            "scripts/build_hub.py",
            "scripts/build_index.py",
        ):
            self.assertIn(script, build_runs)

    def test_update_workflow_sign_validator_rejects_oracle_payloads(self):
        upd = parse_workflow_yaml((ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8"))
        sign_runs = "\n".join(
            st["run"] for st in upd["jobs"]["sign"]["steps"] if isinstance(st.get("run"), str)
        )
        sign_py = extract_heredoc_python(sign_runs, "PY_SIGN_VALIDATE")

        def run_validator(cwd: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", sign_py],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                check=False,
            )

        sha0 = "0" * 64
        sha1 = "1" * 64
        sha2 = "2" * 64
        commit = "a" * 40
        url_tpl = (
            "https://raw.githubusercontent.com/ghost-land/3dsdb/"
            "{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg"
        )
        valid_index = (
            "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra\n"
            "meta\tschema_version\t1\t0\t0\t0\t\n"
            "meta\tsigned_at\t1700000000\t0\t0\t0\t\n"
            f"meta\t3dsdb_commit\t{commit}\t0\t0\t0\t{url_tpl}\n"
            f"desc\t3ds\t{sha0}\t1024\t512\t10\tshards=256;max_raw=512;max_z=256;with_desc=10;with_shots=5\n"
            f"shots\t3ds\t{sha1}\t200\t120\t5\tpacked_sha256={sha2};path=shots/3ds.shots.tsv.gz\n"
            f"collections\tall\t{sha1}\t100\t80\t0\tentries=0;packed_sha256={sha2};path=collections.tsv.gz\n"
        )
        valid_index_v2 = (
            "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra\n"
            "meta\tschema_version\t2\t0\t0\t0\t\n"
            "meta\tsigned_at\t1700000000\t0\t0\t0\t\n"
            f"meta\t3dsdb_commit\t{commit}\t0\t0\t0\t{url_tpl}\n"
            f"desc\t3ds\t{sha0}\t1024\t512\t10\tshards=256;max_raw=512;max_z=256;with_desc=10;with_shots=5\n"
            f"desc_pack\t3ds\t{sha0}\t1024\t512\t10\tformat=kgbd1z32;blocks=1;max_block_z=512;with_desc=10;with_shots=5;path=desc/3ds.kgbd\n"
            f"shots\t3ds\t{sha1}\t200\t120\t5\tpacked_sha256={sha2};path=shots/3ds.shots.tsv.gz\n"
            f"collections\tall\t{sha1}\t100\t80\t0\tentries=0;packed_sha256={sha2};path=collections.tsv.gz\n"
            f"hub\tall\t{sha1}\t2000\t800\t10\tshelves=2;rows=10;packed_sha256={sha2};path=discovery.hub.tsv.gz\n"
            f"ranks\t3ds\t{sha1}\t500\t200\t5\tschema=2;packed_sha256={sha2};path=ranks/v2/3ds.ranks.tsv.gz\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "out").mkdir()
            (work / "out" / "store.index.tsv").write_text(valid_index, encoding="utf-8")
            (work / "out" / "store.index.v2.tsv").write_text(valid_index_v2, encoding="utf-8")
            ok = run_validator(work)
            self.assertEqual(ok.returncode, 0, msg=ok.stderr)

        bad_cases = (
            ("arbitrary blob", "not a store index\n", valid_index_v2),
            ("empty file", "", valid_index_v2),
            ("oversized > 65536", valid_index + ("# pad\n" * 12000), valid_index_v2),
            ("signed_at zero", valid_index.replace("1700000000", "0"), valid_index_v2),
            (
                "unknown meta key",
                valid_index.replace("meta\tsigned_at", "meta\tcustom_blob\tfoo\t0\t0\t0\t\nmeta\tsigned_at"),
                valid_index_v2,
            ),
            ("bad sha256", valid_index.replace(sha0, "not-a-sha256"), valid_index_v2),
            ("meta only with zero artifacts", "\n".join(valid_index.splitlines()[:4]) + "\n", valid_index_v2),
            ("crlf", valid_index.replace("\n", "\r\n"), valid_index_v2),
            ("v2 row smuggled into v1", valid_index_v2.replace("schema_version\t2", "schema_version\t1"), valid_index_v2),
            ("v1 schema_version in v2", valid_index, valid_index_v2.replace("schema_version\t2", "schema_version\t1")),
            ("divergent v1/v2 signed_at", valid_index, valid_index_v2.replace("1700000000", "1700000001")),
            ("divergent v1/v2 3dsdb_commit", valid_index, valid_index_v2.replace(commit, "b" * 40)),
            ("divergent v1/v2 desc row", valid_index, valid_index_v2.replace(f"desc\t3ds\t{sha0}", f"desc\t3ds\t{sha1}")),
            ("divergent v1/v2 shots row", valid_index, valid_index_v2.replace("shots\t3ds\t" + sha1, "shots\t3ds\t" + sha0)),
            ("divergent v1/v2 collections row", valid_index, valid_index_v2.replace("entries=0;", "entries=1;")),
            ("v2 desc_pack count > 65536", valid_index, valid_index_v2.replace("\t1024\t512\t10\tformat=", "\t1024\t512\t65537\tformat=")),
            ("v2 desc_pack blocks > 4096", valid_index, valid_index_v2.replace("blocks=1;", "blocks=4097;")),
            ("v2 desc_pack max_block_z > 32768", valid_index, valid_index_v2.replace("max_block_z=512;", "max_block_z=32769;")),
            ("v2 desc_pack legacy max_raw", valid_index, valid_index_v2.replace("max_block_z=512;", "max_raw=512;")),
            ("v2 hub count > 1500", valid_index, valid_index_v2.replace("\t2000\t800\t10\t", "\t2000\t800\t1501\t")),
            ("v2 hub > 96 KiB", valid_index, valid_index_v2.replace("\t2000\t800\t10\t", "\t2000\t98305\t10\t")),
            ("v2 hub raw > 384 KiB", valid_index, valid_index_v2.replace("\t2000\t800\t10\t", "\t393217\t800\t10\t")),
            ("v2 ranks count > 32768", valid_index, valid_index_v2.replace("\t500\t200\t5\tschema=2;", "\t500\t200\t32769\tschema=2;")),
            ("v2 ranks packed > 256 KiB", valid_index, valid_index_v2.replace("\t500\t200\t5\tschema=2;", "\t500\t262145\t5\tschema=2;")),
            ("v2 ranks raw > 1 MiB", valid_index, valid_index_v2.replace("\t500\t200\t5\tschema=2;", "\t1048577\t200\t5\tschema=2;")),
            ("v2 ranks missing schema=2", valid_index, valid_index_v2.replace("schema=2;", "")),
        )
        for label, payload_v1, payload_v2 in bad_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                (work / "out").mkdir()
                (work / "out" / "store.index.tsv").write_text(payload_v1, encoding="utf-8")
                (work / "out" / "store.index.v2.tsv").write_text(payload_v2, encoding="utf-8")
                res = run_validator(work)
                self.assertNotEqual(res.returncode, 0, msg=f"sign validator accepted {label}")

        # Symlinked store.index.tsv and unexpected extra file in out/ must both fail.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            target = work / "real.tsv"
            target.write_text(valid_index, encoding="utf-8")
            (work / "out").mkdir()
            (work / "out" / "store.index.tsv").symlink_to(target)
            (work / "out" / "store.index.v2.tsv").write_text(valid_index_v2, encoding="utf-8")
            res = run_validator(work)
            self.assertNotEqual(res.returncode, 0, "sign validator accepted symlinked store.index.tsv")

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "out").mkdir()
            (work / "out" / "store.index.tsv").write_text(valid_index, encoding="utf-8")
            (work / "out" / "store.index.v2.tsv").write_text(valid_index_v2, encoding="utf-8")
            (work / "out" / "extra.bin").write_bytes(b"rogue")
            res = run_validator(work)
            self.assertNotEqual(res.returncode, 0, "sign validator accepted extra file in out/")

    def test_update_workflow_publish_verifier_rejects_smuggled_files_and_symlinks(self):
        upd = parse_workflow_yaml((ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8"))
        pub_runs = "\n".join(
            st["run"] for st in upd["jobs"]["publish"]["steps"] if isinstance(st.get("run"), str)
        )
        verify_py = extract_heredoc_python(pub_runs, "PY_VERIFY_BUNDLE")

        def make_valid_bundle(base: Path) -> None:
            import struct
            import zlib

            out = base / "out"
            desc_3ds = out / "desc" / "3ds"
            shots_dir = out / "shots"
            ranks_v2_dir = out / "ranks" / "v2"
            desc_3ds.mkdir(parents=True)
            shots_dir.mkdir(parents=True)
            ranks_v2_dir.mkdir(parents=True)

            manifest_rows = ["shard\traw_bytes\tz_bytes\tkeys\ttexts\tsha256"]
            total_raw = 0
            total_z = 0
            max_raw = 0
            max_z = 0

            for idx in range(256):
                raw_shard = b"kgb-desc\t1\t3ds\n"
                z_shard = zlib.compress(raw_shard, 9)
                (desc_3ds / f"{idx:02x}.z").write_bytes(z_shard)
                total_raw += len(raw_shard)
                total_z += len(z_shard)
                max_raw = max(max_raw, len(raw_shard))
                max_z = max(max_z, len(z_shard))
                manifest_rows.append(
                    f"{idx:02x}\t{len(raw_shard)}\t{len(z_shard)}\t0\t0\t{hashlib.sha256(z_shard).hexdigest()}"
                )
            manifest_bytes = ("\n".join(manifest_rows) + "\n").encode("utf-8")
            (desc_3ds / "manifest.tsv").write_bytes(manifest_bytes)

            # Empty valid 32-byte KGBD1-Z32 pack.
            hdr28 = struct.pack("<8sHHIIII", b"KGBD1Z32", 0, 20, 0, 0, 32, 32)
            pack_bytes = hdr28 + struct.pack("<I", zlib.crc32(hdr28) & 0xFFFF_FFFF)
            (out / "desc" / "3ds.kgbd").write_bytes(pack_bytes)

            shots_raw = b"title\tfolder\tcount\n00040000FFF00100\tbase\t2\n"
            shots_gz = gzip.compress(shots_raw, compresslevel=9, mtime=0)
            (shots_dir / "3ds.shots.tsv.gz").write_bytes(shots_gz)

            col_raw = b"kgb-collections\t1\n"
            col_gz = gzip.compress(col_raw, compresslevel=9, mtime=0)
            (out / "collections.tsv.gz").write_bytes(col_gz)

            hub_raw = b"kgb-hub\t1\n"
            hub_gz = gzip.compress(hub_raw, compresslevel=9, mtime=0)
            (out / "discovery.hub.tsv.gz").write_bytes(hub_gz)

            ranks_raw = b"game_key\tpop_rank\tpop_score\tsales_k\twiki_views_30d\tra_players\tra_achievements\tra_points\tra_ratio_x100\tsignal_src\tbadges_mask\n"
            ranks_gz = gzip.compress(ranks_raw, compresslevel=9, mtime=0)
            (ranks_v2_dir / "3ds.ranks.tsv.gz").write_bytes(ranks_gz)

            url_tpl = (
                "https://raw.githubusercontent.com/ghost-land/3dsdb/"
                "{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg"
            )
            common_desc_shots_col = (
                f"desc\t3ds\t{hashlib.sha256(manifest_bytes).hexdigest()}\t{total_raw}\t{total_z}\t0\t"
                f"shards=256;max_raw={max_raw};max_z={max_z};with_desc=0;with_shots=0\n"
            )
            shots_line = (
                f"shots\t3ds\t{hashlib.sha256(shots_raw).hexdigest()}\t{len(shots_raw)}\t{len(shots_gz)}\t1\t"
                f"packed_sha256={hashlib.sha256(shots_gz).hexdigest()};path=shots/3ds.shots.tsv.gz\n"
            )
            col_line = (
                f"collections\tall\t{hashlib.sha256(col_raw).hexdigest()}\t{len(col_raw)}\t{len(col_gz)}\t0\t"
                f"entries=0;packed_sha256={hashlib.sha256(col_gz).hexdigest()};path=collections.tsv.gz\n"
            )
            index_text = (
                "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra\n"
                "meta\tschema_version\t1\t0\t0\t0\t\n"
                "meta\tsigned_at\t1700000000\t0\t0\t0\t\n"
                f"meta\t3dsdb_commit\t{'a' * 40}\t0\t0\t0\t{url_tpl}\n"
                + common_desc_shots_col
                + shots_line
                + col_line
            )
            index_v2_text = (
                "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra\n"
                "meta\tschema_version\t2\t0\t0\t0\t\n"
                "meta\tsigned_at\t1700000000\t0\t0\t0\t\n"
                f"meta\t3dsdb_commit\t{'a' * 40}\t0\t0\t0\t{url_tpl}\n"
                + common_desc_shots_col
                + f"desc_pack\t3ds\t{hashlib.sha256(pack_bytes).hexdigest()}\t0\t{len(pack_bytes)}\t0\t"
                + "format=kgbd1z32;blocks=0;max_block_z=0;with_desc=0;with_shots=0;path=desc/3ds.kgbd\n"
                + shots_line
                + col_line
                + f"hub\tall\t{hashlib.sha256(hub_raw).hexdigest()}\t{len(hub_raw)}\t{len(hub_gz)}\t0\t"
                + f"shelves=0;rows=0;packed_sha256={hashlib.sha256(hub_gz).hexdigest()};path=discovery.hub.tsv.gz\n"
                + f"ranks\t3ds\t{hashlib.sha256(ranks_raw).hexdigest()}\t{len(ranks_raw)}\t{len(ranks_gz)}\t0\t"
                + f"schema=2;packed_sha256={hashlib.sha256(ranks_gz).hexdigest()};path=ranks/v2/3ds.ranks.tsv.gz\n"
            )
            (out / "store.index.tsv").write_text(index_text, encoding="utf-8")
            (out / "store.index.tsv.sig").write_bytes(b"\x11" * 64)
            (out / "store.index.v2.tsv").write_text(index_v2_text, encoding="utf-8")
            (out / "store.index.v2.tsv.sig").write_bytes(b"\x22" * 64)

        def run_verifier(cwd: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", verify_py],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                check=False,
            )

        # Clean valid bundle passes.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            make_valid_bundle(work)
            ok = run_verifier(work)
            self.assertEqual(ok.returncode, 0, msg=ok.stderr)

        # Adversarial bundle mutations must all be rejected.
        def mutate_smuggled_desc(w: Path) -> None:
            (w / "out" / "desc" / "3ds" / "smuggled.txt").write_text("rogue", encoding="utf-8")

        def mutate_smuggled_shots(w: Path) -> None:
            (w / "out" / "shots" / "smuggled.txt").write_text("rogue", encoding="utf-8")

        def mutate_smuggled_dir(w: Path) -> None:
            (w / "out" / "desc" / "3ds" / "extra_dir").mkdir()

        def mutate_symlink_shard(w: Path) -> None:
            p = w / "out" / "desc" / "3ds" / "00.z"
            target = w / "outside.z"
            target.write_bytes(p.read_bytes())
            p.unlink()
            p.symlink_to(target)

        def mutate_tampered_shard(w: Path) -> None:
            p = w / "out" / "desc" / "3ds" / "00.z"
            data = bytearray(p.read_bytes())
            data[-1] ^= 0xFF
            p.write_bytes(bytes(data))

        def mutate_tampered_kgbd(w: Path) -> None:
            p = w / "out" / "desc" / "3ds.kgbd"
            data = bytearray(p.read_bytes())
            data[-1] ^= 0xFF
            p.write_bytes(bytes(data))

        def mutate_tampered_hub(w: Path) -> None:
            p = w / "out" / "discovery.hub.tsv.gz"
            p.write_bytes(gzip.compress(b"tampered\n", compresslevel=9, mtime=0))

        def mutate_tampered_shots(w: Path) -> None:
            p = w / "out" / "shots" / "3ds.shots.tsv.gz"
            p.write_bytes(gzip.compress(b"tampered\n", compresslevel=9, mtime=0))

        def mutate_missing_shard(w: Path) -> None:
            (w / "out" / "desc" / "3ds" / "ff.z").unlink()

        def mutate_kgbd_header(w: Path, *, flags: int = 0, bt_off: int = 32, data_off: int = 32) -> None:
            import struct
            import zlib

            p = w / "out" / "desc" / "3ds.kgbd"
            old_sha = hashlib.sha256(p.read_bytes()).hexdigest()
            hdr28 = struct.pack("<8sHHIIII", b"KGBD1Z32", flags, 20, 0, 0, bt_off, data_off)
            new_blob = hdr28 + struct.pack("<I", zlib.crc32(hdr28) & 0xFFFF_FFFF)
            p.write_bytes(new_blob)
            idx_v2 = w / "out" / "store.index.v2.tsv"
            idx_v2.write_text(
                idx_v2.read_text(encoding="utf-8").replace(old_sha, hashlib.sha256(new_blob).hexdigest()),
                encoding="utf-8",
            )

        for label, mutator in (
            ("smuggled file in out/desc/3ds", mutate_smuggled_desc),
            ("smuggled file in out/shots", mutate_smuggled_shots),
            ("smuggled dir in out/desc/3ds", mutate_smuggled_dir),
            ("symlinked shard file", mutate_symlink_shard),
            ("tampered shard hash", mutate_tampered_shard),
            ("tampered kgbd pack", mutate_tampered_kgbd),
            ("kgbd non-zero header flags", lambda w: mutate_kgbd_header(w, flags=1)),
            ("kgbd invalid block_table_off", lambda w: mutate_kgbd_header(w, bt_off=36)),
            ("kgbd invalid data_off", lambda w: mutate_kgbd_header(w, data_off=28)),
            ("tampered hub gzip", mutate_tampered_hub),
            ("tampered shots gzip", mutate_tampered_shots),
            ("missing shard", mutate_missing_shard),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                make_valid_bundle(work)
                mutator(work)
                res = run_verifier(work)
                self.assertNotEqual(res.returncode, 0, msg=f"publish verifier accepted {label}")

    def test_update_workflow_gametdb_extractor_rejects_zip_bombs_and_traversal(self):
        upd = parse_workflow_yaml((ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8"))
        build_runs = "\n".join(
            st["run"] for st in upd["jobs"]["build"]["steps"] if isinstance(st.get("run"), str)
        )
        extract_py = extract_heredoc_python(build_runs, "PY_GAMETDB")

        def run_extract(zip_path: Path, xml_name: str, out_path: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", extract_py, str(zip_path), xml_name, str(out_path)],
                capture_output=True,
                text=True,
                check=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Valid single-member zip succeeds (both direct Python and real bash heredoc execution).
            good_zip = base / "good.zip"
            with zipfile.ZipFile(good_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("3dstdb.xml", "<datafile></datafile>\n")
            out_xml = base / "3dstdb.xml"
            res = run_extract(good_zip, "3dstdb.xml", out_xml)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(out_xml.read_text(encoding="utf-8"), "<datafile></datafile>\n")

            bash_out_xml = base / "bash-3dstdb.xml"
            bash_snippet = (
                "set -euo pipefail\n"
                'python3 -I -B - "$1" "$2" "$3" <<\'PY_GAMETDB\'\n'
                f"{extract_py}"
                "PY_GAMETDB\n"
            )
            bash_res = subprocess.run(
                ["bash", "-c", bash_snippet, "gametdb-test", str(good_zip), "3dstdb.xml", str(bash_out_xml)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bash_res.returncode, 0, msg=bash_res.stderr)
            self.assertEqual(bash_out_xml.read_text(encoding="utf-8"), "<datafile></datafile>\n")

            # 2. Multi-member zip rejected.
            multi_zip = base / "multi.zip"
            with zipfile.ZipFile(multi_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("3dstdb.xml", "<datafile/>")
                zf.writestr("extra.txt", "rogue")
            self.assertNotEqual(run_extract(multi_zip, "3dstdb.xml", base / "m.xml").returncode, 0)

            # 3. Path traversal member rejected.
            trav_zip = base / "trav.zip"
            with zipfile.ZipFile(trav_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("../3dstdb.xml", "<datafile/>")
            self.assertNotEqual(run_extract(trav_zip, "3dstdb.xml", base / "t.xml").returncode, 0)

            # 4. Symlink member rejected.
            sym_zip = base / "sym.zip"
            with zipfile.ZipFile(sym_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zi = zipfile.ZipInfo("3dstdb.xml")
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, "/etc/passwd")
            self.assertNotEqual(run_extract(sym_zip, "3dstdb.xml", base / "s.xml").returncode, 0)

            # 5. Zip bomb exceeding 64 MiB decompressed cap rejected.
            bomb_zip = base / "bomb.zip"
            with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("3dstdb.xml", b"0" * (65 * 1024 * 1024))
            self.assertNotEqual(run_extract(bomb_zip, "3dstdb.xml", base / "b.xml").returncode, 0)

    def test_update_workflow_retro_verifier_checks_all_tables(self):
        upd = parse_workflow_yaml((ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8"))
        build_runs = "\n".join(
            st["run"] for st in upd["jobs"]["build"]["steps"] if isinstance(st.get("run"), str)
        )
        retro_py = extract_heredoc_python(build_runs, "PY_RETRO")

        def run_retro(tables_dir: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", retro_py, str(tables_dir)],
                capture_output=True,
                text=True,
                check=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "tables"
            tdir.mkdir()
            blobs = {
                "nds": b"serial\tname\nNTR1\tSample DS\n",
                "dsi": b"serial\tname\nTWL1\tSample DSi\n",
                "gba": b"crc\tname\n12345678\tSample GBA\n",
            }
            idx_lines = ["table\trows\tsha256\tbytes\tpacked"]
            for name, data in sorted(blobs.items()):
                (tdir / f"{name}.tsv").write_bytes(data)
                idx_lines.append(f"{name}\t1\t{hashlib.sha256(data).hexdigest()}\t{len(data)}\t10")
            (tdir / "index.tsv").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
            (tdir / "index.tsv.sig").write_bytes(b"\x22" * 64)

            ranks_raw = b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\n12345678\t1\t50\t10\t100\t1.20\t20\n"
            ranks_gz = gzip.compress(ranks_raw, compresslevel=9, mtime=0)
            (tdir / "gba.ranks.tsv.gz").write_bytes(ranks_gz)
            (tdir / "ranks.index.tsv").write_text(
                "table\trows\tsha256\tbytes\tpacked\n"
                f"gba.ranks\t1\t{hashlib.sha256(ranks_raw).hexdigest()}\t{len(ranks_raw)}\t{len(ranks_gz)}\n",
                encoding="utf-8",
            )
            (tdir / "ranks.index.tsv.sig").write_bytes(b"\x33" * 64)

            ok = run_retro(tdir)
            self.assertEqual(ok.returncode, 0, msg=ok.stderr)

            # Missing ranks.index.tsv or ranks.index.tsv.sig must fail unconditionally!
            (tdir / "ranks.index.tsv.sig").unlink()
            missing_sig = run_retro(tdir)
            self.assertNotEqual(missing_sig.returncode, 0, "retro verifier accepted missing ranks.index.tsv.sig")
            (tdir / "ranks.index.tsv.sig").write_bytes(b"\x33" * 64)

            # Tampering non-nds/dsi table (gba.tsv) must fail!
            (tdir / "gba.tsv").write_bytes(b"crc\tname\n99999999\tTampered GBA\n")
            bad = run_retro(tdir)
            self.assertNotEqual(bad.returncode, 0, "retro verifier failed to catch tampered gba.tsv")

            # Restore gba.tsv and tamper gba.ranks.tsv.gz -> must fail!
            (tdir / "gba.tsv").write_bytes(blobs["gba"])
            (tdir / "gba.ranks.tsv.gz").write_bytes(ranks_gz + b"\x00")
            bad_rk = run_retro(tdir)
            self.assertNotEqual(bad_rk.returncode, 0, "retro verifier accepted size-mismatched gba.ranks.tsv.gz")

            # Restore gba.ranks.tsv.gz and add an unlisted rogue table -> must fail!
            (tdir / "gba.ranks.tsv.gz").write_bytes(ranks_gz)
            (tdir / "rogue.tsv").write_bytes(b"crc\tname\n")
            bad2 = run_retro(tdir)
            self.assertNotEqual(bad2.returncode, 0, "retro verifier accepted unlisted rogue.tsv")

    def test_workflow_auditor_rejects_malformed_and_insecure_workflows(self):
        bad_yamls = (
            "name: Bad\non:\n\tpush:\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-24.04\n",
            "name: 'Unclosed\non:\n  push:\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-24.04\n",
            "name: Bad\non:\n  push:\npermissions:\n  contents: read\njobs:\n  a:\n    needs: [x, y\n    runs-on: ubuntu-24.04\n",
            "name: Bad\non:\n  push:\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-24.04\n  a:\n    runs-on: ubuntu-24.04\n",
            "name: Bad\r\non:\n  push:\n",
        )
        for sample in bad_yamls:
            with self.subTest(bad_yaml=sample[:32]), self.assertRaises(YamlSyntaxError):
                parse_workflow_yaml(sample, "bad.yml")

        insecure_cases = (
            (
                "unpinned action",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
""",
            ),
            (
                "top-level write permission",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: write
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
""",
            ),
            (
                "read-only checkout missing persist-credentials false",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
""",
            ),
            (
                "write-job checkout missing persist-credentials false",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  publish:
    runs-on: ubuntu-24.04
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
""",
            ),
            (
                "signing without store.pub verification",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  sign:
    runs-on: ubuntu-24.04
    steps:
      - run: |
          openssl pkeyutl -sign -inkey "$key" -rawin -in out/store.index.tsv -out out/store.index.tsv.sig
""",
            ),
            (
                "internal design jargon",
                "name: Bad\non:\n  workflow_dispatch:\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo 'Way "
                + "A'\n",
            ),
            (
                "expression injection inside run",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - run: echo "${{ github.event.inputs.publish }}"
""",
            ),
            (
                "broken bash syntax in run",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - run: |
          if [ -f foo ]; then
            echo missing fi
""",
            ),
            (
                "indented python heredoc inside bash function",
                """name: Bad
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - run: |
          helper() {
            python3 -I -B - <<'PY_BAD'
            import sys
            print(sys.version)
          PY_BAD
          }
""",
            ),
        )
        for label, sample in insecure_cases:
            with self.subTest(case=label):
                errs = audit_workflow_text(sample, f"{label}.yml")
                self.assertNotEqual(errs, [], msg=f"workflow auditor failed to reject {label}")

    def test_collections_readme_lists_all_allowed_platforms(self):
        spec = importlib.util.spec_from_file_location(
            "scripts.validate_collections", ROOT / "scripts" / "validate_collections.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["scripts.validate_collections"] = mod
        spec.loader.exec_module(mod)

        readme_text = (ROOT / "collections" / "README.md").read_text(encoding="utf-8")
        platform_lines = [ln for ln in readme_text.splitlines() if ln.startswith("| `platform` |")]
        self.assertEqual(len(platform_lines), 1, "expected one platform row in collections/README.md")
        documented = set(re.findall(r"`([a-z0-9]+)`", platform_lines[0].split("|")[2]))
        self.assertEqual(documented, set(mod.ALLOWED_PLATFORMS))

    def test_forbidden_patterns_catch_synthetic_leaks(self):
        samples = (
            "local/" + bytes.fromhex("6875623364").decode("ascii") + "/agents",
            bytes.fromhex("6261636b6c6f67").decode("ascii") + "/tasks",
            "Way " + "A template",
            "templates/" + "way_" + "a.rsf",
        )
        for sample in samples:
            self.assertTrue(
                any(pat.search(sample) for _, pat in FORBIDDEN_PATTERNS),
                msg=f"forbidden patterns missed synthetic leak: {sample!r}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
