#!/usr/bin/env python3
"""Convert LaTeX blog posts into Quarto .qmd files."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
LATEX_DIR = REPO_ROOT / "blog" / "latex"
BLOG_DIR = REPO_ROOT / "blog"
GENERATED_NOTICE = (
    "<!-- AUTO-GENERATED from blog/latex source. "
    "Edit the .tex file instead. -->"
)


def extract_commented_yaml(tex_text: str) -> tuple[str, str]:
    """Extract initial %-commented YAML front matter from a .tex file."""
    lines = tex_text.splitlines(keepends=True)
    first_content_line = 0
    while first_content_line < len(lines) and lines[first_content_line].strip() == "":
        first_content_line += 1

    if first_content_line >= len(lines):
        return "", tex_text

    opening = re.match(r"^\s*%\s*---\s*$", lines[first_content_line].strip("\n"))
    if not opening:
        return "", tex_text

    closing_index = None
    for idx in range(first_content_line + 1, len(lines)):
        if re.match(r"^\s*%\s*---\s*$", lines[idx].strip("\n")):
            closing_index = idx
            break

    if closing_index is None:
        return "", tex_text

    yaml_lines = []
    for line in lines[first_content_line + 1 : closing_index]:
        # Strip one leading '%' marker from commented YAML lines.
        yaml_lines.append(re.sub(r"^\s*%\s?", "", line.rstrip("\n")))

    remaining = "".join(lines[:first_content_line] + lines[closing_index + 1 :])
    yaml_text = "\n".join(yaml_lines).strip()
    return yaml_text, remaining


THEOREM_LIKE_ENVS = (
    "theorem",
    "lemma",
    "proposition",
    "corollary",
    "definition",
    "remark",
    "example",
    "conjecture",
    "claim"
)

_THEOREM_TITLE_RE = re.compile(
    r"\\begin\{(" + "|".join(THEOREM_LIKE_ENVS) + r")\}"
    r"\s*\n?\s*\[([^\]]*)\]\s*"
)


def convert_theorem_titles(latex_text: str) -> str:
    """Rewrite `\\begin{theorem}[Title]` into a bold lead-in Pandoc keeps.

    Pandoc's LaTeX reader silently drops a `[...]` immediately following
    `\\begin{env}` for environments it doesn't recognize (it treats it as an
    optional argument), so amsthm-style named theorems lose their title
    during conversion unless we move the title into the body text first.
    """
    return _THEOREM_TITLE_RE.sub(lambda m: f"\\begin{{{m.group(1)}}}\n\\textbf{{({m.group(2)}).}} ", latex_text)


_ALIGNED_RE = re.compile(r"\\(begin|end)\{aligned\}")
_EQREF_RE = re.compile(
    r"\[\\\[([^\]]+)\\\]\]\(#[^)]+\)\{reference-type=\"ref\"\s*reference=\"[^\"]+\"\}"
)
_BLANK_LINE_BEFORE_END_ALIGN_RE = re.compile(r"\n[ \t]*\n(\s*\\end\{align\})")


def restore_align_environments(markdown_text: str) -> str:
    """Undo Pandoc's `align` -> `aligned` rewrite, and clean up a blank-line
    artifact Pandoc's writer leaves before some `\\end{align}` closings
    (typically when the last row has a trailing `& \\text{...}` annotation).

    Our .tex sources always use the numbered `align` environment (relying
    on MathJax's `tags: "ams"` for automatic equation numbering), but
    Pandoc's markdown writer renders every AMS alignment environment as an
    unnumbered `aligned` inside `$$...$$`. Restoring the environment name
    keeps numbering/`\\label`/`\\eqref` working the way the source intended.

    The blank line matters more than it looks: a blank line inside a
    `$$\\begin{align}...\\end{align}$$` span ends the markdown paragraph
    there, so Quarto's own markdown-to-HTML pass mispairs the surrounding
    `$$` delimiters with the *next* align block's `$$` instead of this
    one's, silently swallowing everything in between (including its own
    `$...$` math) into one bogus display-math span.
    """
    markdown_text = _ALIGNED_RE.sub(lambda m: f"\\{m.group(1)}{{align}}", markdown_text)
    markdown_text = _BLANK_LINE_BEFORE_END_ALIGN_RE.sub(r"\n\1", markdown_text)
    return markdown_text


def restore_eqref_links(markdown_text: str) -> str:
    """Turn Pandoc's crossref link syntax for a bare `\\ref{...}` back into
    a bare MathJax `\\eqref{...}` call, since we don't wire up Quarto
    crossrefs for these labels.

    Deliberately NOT wrapped in `\\(...\\)`: this Pandoc/Quarto config
    doesn't treat `\\(`/`\\)` as inline-math delimiters (they just get
    unescaped to literal parens), but it *does* auto-recognize a bare
    `\\eqref{...}`/`\\ref{...}` as math on its own, the same way it
    auto-recognizes `\\begin{align}` without needing `$$`. Wrapping it in
    `\\(...\\)` leaves stray literal "(" ")" around the rendered number.
    """
    return _EQREF_RE.sub(lambda m: f"\\eqref{{{m.group(1)}}}", markdown_text)


_PROOF_LABEL_RE = re.compile(r"(^:::\s+proof\s*\n)\*Proof\.\*\s*", re.MULTILINE)


def strip_redundant_proof_label(markdown_text: str) -> str:
    """Drop the leading `*Proof.*` Pandoc's LaTeX reader bakes into the text
    of a `\\begin{proof}` div. Quarto's own HTML writer unconditionally adds
    its own "Proof." `.proof-title` label to any `.proof`-classed div, so
    leaving Pandoc's copy in produces a visible "Proof. Proof." duplicate."""
    return _PROOF_LABEL_RE.sub(r"\1", markdown_text)


# Environments Quarto's crossref extension natively numbers/styles when
# given an `{#PREFIX-slug}` div id (https://quarto.org/docs/authoring/
# cross-references.html#theorems-and-proofs). Anything else (remark, claim,
# proof, ...) is left as a bare `::: name` div and styled/labeled by our own
# CSS instead.
NUMBERED_ENV_PREFIXES = {
    "theorem": "thm",
    "lemma": "lem",
    "proposition": "prp",
    "corollary": "cor",
    "conjecture": "cnj",
    "definition": "def",
    "example": "exm",
}

_DIV_OPEN_RE = re.compile(r"^:::\s+([a-zA-Z][a-zA-Z0-9_-]*)\s*$")
_BOLD_TITLE_RE = re.compile(r"^\*\*\(([^)]+)\)\.\*\*\s*")


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "untitled"


def assign_theorem_ids(markdown_text: str) -> str:
    """Turn `::: theorem` / `::: definition` / ... fenced divs into Quarto's
    native `::: {#thm-slug}` form so they get automatic "Theorem 1 (Title)"
    numbering and styling instead of our own hand-rolled label.

    Pulls the bold `**(Title).**` lead-in that `convert_theorem_titles` left
    in the body (see above) out into a `## Title` heading, which is the
    syntax Quarto's crossref filter reads the parenthetical name from.
    """
    lines = markdown_text.splitlines()
    trailing_newline = markdown_text.endswith("\n")
    output: list[str] = []
    used_ids: dict[str, int] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _DIV_OPEN_RE.match(line)
        env = m.group(1) if m else None
        if env in NUMBERED_ENV_PREFIXES:
            j = i + 1
            body = []
            while j < len(lines) and lines[j].strip() != ":::":
                body.append(lines[j])
                j += 1
            if j == len(lines):
                # No matching close found on this pass; leave untouched.
                output.append(line)
                i += 1
                continue

            title = None
            if body and body[0].strip():
                tm = _BOLD_TITLE_RE.match(body[0])
                if tm:
                    title = tm.group(1)
                    body[0] = _BOLD_TITLE_RE.sub("", body[0], count=1)

            prefix = NUMBERED_ENV_PREFIXES[env]
            slug_base = f"{prefix}-{_slugify(title) if title else env}"
            used_ids[slug_base] = used_ids.get(slug_base, 0) + 1
            div_id = slug_base if used_ids[slug_base] == 1 else f"{slug_base}-{used_ids[slug_base]}"

            output.append(f"::: {{#{div_id}}}")
            if title:
                output.append(f"## {title}")
                output.append("")
            output.extend(body)
            output.append(":::")
            i = j + 1
            continue
        output.append(line)
        i += 1

    result = "\n".join(output)
    return result + "\n" if trailing_newline and not result.endswith("\n") else result


def convert_sidework_blocks(markdown_text: str) -> str:
    """Convert LaTeX sidework environment markers to Quarto margin divs."""
    output_lines: list[str] = []
    in_sidework = False

    for line in markdown_text.splitlines():
        # Pandoc often maps unknown LaTeX environments to fenced divs.
        if re.match(r"^\s*:::\s*sidework\s*$", line) or re.match(
            r"^\s*:::\s*\{[^}]*\.sidework[^}]*\}\s*$", line
        ):
            output_lines.append("::: column-margin")
            in_sidework = True
            continue
        if re.match(r"^\s*\\begin\{sidework\}\s*$", line):
            output_lines.append("::: column-margin")
            in_sidework = True
            continue
        if in_sidework and re.match(r"^\s*:::\s*$", line):
            output_lines.append(":::")
            in_sidework = False
            continue
        if re.match(r"^\s*\\end\{sidework\}\s*$", line):
            output_lines.append(":::")
            in_sidework = False
            continue
        output_lines.append(line)

    if in_sidework:
        output_lines.append(":::")

    return "\n".join(output_lines).rstrip() + "\n"


def run_pandoc(latex_text: str, pandoc_cmd: list[str]) -> str:
    """Convert latex body text to Quarto-friendly markdown."""
    result = subprocess.run(
        [
            *pandoc_cmd,
            "--from=latex",
            "--to=markdown+tex_math_dollars+fenced_divs",
            "--wrap=none",
            # \section/\subsection/\paragraph map to h1/h2/h4 by default;
            # shift by one so \section lines up with the site's existing
            # ## top-level post headings.
            "--shift-heading-level-by=1",
        ],
        input=latex_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "Pandoc conversion failed.")
    return result.stdout


def resolve_inputs(only: str | None) -> list[Path]:
    if only:
        candidate = Path(only)
        if not candidate.is_absolute():
            candidate = (REPO_ROOT / only).resolve()
        if not candidate.exists():
            fallback = LATEX_DIR / only
            if fallback.exists():
                candidate = fallback
            else:
                raise FileNotFoundError(
                    f"Requested source file does not exist: {only}"
                )
        if candidate.suffix != ".tex":
            raise ValueError("The --only input must be a .tex file.")
        return [candidate]

    tex_files = sorted(LATEX_DIR.glob("*.tex"))
    return [
        path
        for path in tex_files
        if not path.name.startswith("_") and path.name != "post_template.tex"
    ]


def resolve_pandoc_command(pandoc_bin: str) -> list[str]:
    if Path(pandoc_bin).exists() or shutil.which(pandoc_bin):
        return [pandoc_bin]

    # Common local setup: pandoc is bundled through Quarto.
    if pandoc_bin == "pandoc" and shutil.which("quarto"):
        return ["quarto", "pandoc"]

    raise FileNotFoundError(
        f"Could not find pandoc executable: '{pandoc_bin}'. "
        "Install Pandoc/Quarto or pass --pandoc-path."
    )


def render_one(tex_path: Path, pandoc_cmd: list[str], dry_run: bool) -> Path:
    raw_text = tex_path.read_text(encoding="utf-8")
    yaml_text, latex_body = extract_commented_yaml(raw_text)
    latex_body = convert_theorem_titles(latex_body)
    markdown = run_pandoc(latex_body, pandoc_cmd)
    markdown = convert_sidework_blocks(markdown)
    markdown = restore_align_environments(markdown)
    markdown = restore_eqref_links(markdown)
    markdown = strip_redundant_proof_label(markdown)
    markdown = assign_theorem_ids(markdown)

    sections = []
    if yaml_text:
        sections.extend(["---", yaml_text, "---", ""])
    sections.extend([GENERATED_NOTICE, "", markdown.rstrip(), ""])
    output_text = "\n".join(sections)

    output_path = BLOG_DIR / f"{tex_path.stem}.qmd"
    if dry_run:
        print(f"[dry-run] Would write {output_path.relative_to(REPO_ROOT)}")
    else:
        output_path.write_text(output_text, encoding="utf-8")
        print(f"Wrote {output_path.relative_to(REPO_ROOT)}")
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Convert LaTeX blog posts (blog/latex/*.tex) to blog/*.qmd"
    )
    parser.add_argument(
        "--only",
        help="Convert a single .tex file (absolute path or repo-relative path).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned outputs without writing files.",
    )
    parser.add_argument(
        "--pandoc-path",
        default=os.environ.get("PANDOC_PATH", "pandoc"),
        help="Pandoc binary path or command name (default: pandoc).",
    )
    args = parser.parse_args()

    try:
        pandoc_cmd = resolve_pandoc_command(args.pandoc_path)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not LATEX_DIR.exists():
        print(
            "No blog/latex directory found. "
            "Create it and add .tex posts before running conversion."
        )
        return 0

    try:
        tex_inputs = resolve_inputs(args.only)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not tex_inputs:
        print("No .tex files found in blog/latex; nothing to convert.")
        return 0

    failed = False
    for tex_path in tex_inputs:
        try:
            render_one(tex_path, pandoc_cmd, args.dry_run)
        except Exception as exc:  # noqa: BLE001
            failed = True
            print(
                f"ERROR converting {tex_path.relative_to(REPO_ROOT)}: {exc}",
                file=sys.stderr,
            )

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
