#!/usr/bin/env python3
"""Public repository hygiene, markdown single-line, workflow security, and schema checks."""

import importlib.util
import re
import subprocess
import sys
import unittest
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

BINARY_ARTIFACT_SUFFIXES = frozenset({".z", ".gz", ".sig"})
BLOCK_SCALAR_MARKERS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})
PINNED_ACTION_RE = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$"
)
LOCAL_WORKFLOW_RE = re.compile(r"^\./\.github/workflows/[A-Za-z0-9_.-]+\.yml$")
KEY_CHAR_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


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

        job_perms = job_def.get("permissions") if "permissions" in job_def else top_perms
        is_write_job = isinstance(job_perms, dict) and job_perms.get("contents") == "write"
        job_runs: list[str] = []

        for idx, step in enumerate(steps, start=1):
            if not isinstance(step, dict):
                errors.append(f"{ctx}: job {job_name!r} step #{idx} must be a mapping")
                continue
            step_uses = step.get("uses")
            if step_uses is not None:
                if not isinstance(step_uses, str) or not PINNED_ACTION_RE.match(step_uses):
                    errors.append(f"{ctx}: job {job_name!r} step #{idx} uses unpinned action {step_uses!r}")
                elif step_uses.startswith("actions/checkout@") and not is_write_job:
                    step_with = step.get("with")
                    persist = step_with.get("persist-credentials") if isinstance(step_with, dict) else None
                    if str(persist).lower() != "false":
                        errors.append(
                            f"{ctx}: read-only job {job_name!r} checkout step #{idx} must set persist-credentials: false"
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


def tracked_files() -> list[Path]:
    res = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [ROOT / line for line in res.stdout.splitlines() if line]


class TestRepositoryHygiene(unittest.TestCase):
    def test_license_is_gpl3(self):
        lic = ROOT / "LICENSE"
        self.assertTrue(lic.is_file())
        self.assertEqual(lic.stat().st_size, 35_149)

    def test_no_private_paths_names_or_internal_ids(self):
        hits = []
        for path in tracked_files():
            if path.name == "LICENSE" or path.suffix in BINARY_ARTIFACT_SUFFIXES:
                continue
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT).as_posix()
            for lineno, line in enumerate(text.splitlines(), start=1):
                for label, pattern in FORBIDDEN_PATTERNS:
                    if pattern.search(line):
                        hits.append(f"{rel}:{lineno}: {label}")
        self.assertEqual(hits, [], msg="Public hygiene violations:\n" + "\n".join(hits))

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
        self.assertEqual(jobs["sign"].get("environment"), "release")
        self.assertEqual(jobs["sign"].get("permissions"), {"contents": "read"})
        self.assertEqual(jobs["publish"].get("permissions"), {"contents": "write"})
        self.assertEqual(jobs["publish"].get("needs"), ["build", "sign"])

        # sign must sparse-checkout ONLY store.pub with persist-credentials: false.
        sign_checkouts = [
            st for st in jobs["sign"]["steps"] if str(st.get("uses", "")).startswith("actions/checkout@")
        ]
        self.assertEqual(len(sign_checkouts), 1)
        sign_with = sign_checkouts[0].get("with") or {}
        self.assertEqual(str(sign_with.get("persist-credentials")).lower(), "false")
        self.assertEqual(sign_with.get("sparse-checkout"), "store.pub")
        self.assertEqual(str(sign_with.get("sparse-checkout-cone-mode")).lower(), "false")

        sign_runs = "\n".join(st["run"] for st in jobs["sign"]["steps"] if isinstance(st.get("run"), str))
        self.assertIn("STORE_SIGNING_KEY", json_like := str(jobs["sign"]["steps"]))
        self.assertIn("store.pub", sign_runs)
        self.assertIn(
            'openssl pkeyutl -sign -inkey "$key" -rawin -in out/store.index.tsv -out out/store.index.tsv.sig',
            sign_runs,
        )
        self.assertIn(
            "openssl pkeyutl -verify -pubin -inkey store.pub -rawin -in out/store.index.tsv -sigfile out/store.index.tsv.sig",
            sign_runs,
        )
        self.assertNotEqual(json_like, "")

        # publish must verify store.index.tsv.sig against store.pub and run tests/run.sh.
        pub_runs = "\n".join(st["run"] for st in jobs["publish"]["steps"] if isinstance(st.get("run"), str))
        self.assertRegex(pub_runs, r"openssl\s+pkeyutl\s+-verify\b[^\n]*-pubin\s+-inkey\s+store\.pub\b")
        self.assertIn("bash tests/run.sh", pub_runs)
        self.assertIn("github-actions[bot]", pub_runs)

        # build must invoke prepare_3dsdb, build_shards, build_collections, and build_index.
        build_runs = "\n".join(st["run"] for st in jobs["build"]["steps"] if isinstance(st.get("run"), str))
        for script in (
            "scripts/prepare_3dsdb.py",
            "scripts/build_shards.py",
            "scripts/build_collections.py",
            "scripts/build_index.py",
        ):
            self.assertIn(script, build_runs)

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
