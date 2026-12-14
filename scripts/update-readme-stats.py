"""Regenerate the data-driven parts of README.md from a dataset.

Run after every refresh of the provided dataset:
    python scripts/update-readme-stats.py [--dataset ~/data/haveyoursay/have-your-say]

Rewrites everything between <!-- STATS:<NAME> --> ... <!-- /STATS:<NAME> --> marker pairs in
README.md, so that the numbers in the README never drift from the data. As in
presscorner-builder.
"""

import argparse
import json
import re
from pathlib import Path

import pandas as pd

POSITION_LIKE = r"position|stellungnahme|response|reply|feedback|contribution|consultation|comment|réponse|observaciones|osservazioni"
REPORT_LIKE = r"report|study|studie|annual|brochure|rapport|estudio|studio"


# The text of every block, from the dataset.
def compute_blocks(dataset: Path) -> dict[str, str]:
    manifest = json.loads((dataset / "dataset.json").read_text(encoding="utf-8"))
    as_of = str(manifest.get("updated_at", ""))[:10]
    initiatives = pd.read_parquet(dataset / "initiatives.parquet", columns=["initiative_id"])
    publications = pd.read_parquet(dataset / "publications.parquet", columns=["publication_id"])
    feedback = pd.read_parquet(dataset / "feedback.parquet", columns=["feedback_id", "feedback_kind", "text", "n_attachments", "submitted_at"])
    attachments = pd.read_parquet(dataset / "attachments.parquet", columns=["feedback_id", "pages", "file_name"])
    coverage = pd.read_parquet(dataset / "coverage.parquet")
    kinds = feedback["feedback_kind"].value_counts()

    overview = (
        f"**{len(feedback):,} organisations' feedback** ({kinds.get('written_feedback', 0):,} written feedback, "
        f"{kinds.get('questionnaire', 0):,} questionnaire responses) · {len(attachments):,} attached files · "
        f"{len(initiatives):,} initiatives, {len(publications):,} publications · "
        f"{feedback['submitted_at'].min():%Y-%m-%d} to {feedback['submitted_at'].max():%Y-%m-%d} · as of {as_of}"
    )

    written = feedback[feedback["feedback_kind"] == "written_feedback"]
    chars = written["text"].fillna("").str.len()
    with_file = written["n_attachments"] > 0
    files = attachments.merge(written[["feedback_id"]], on="feedback_id")
    names = files["file_name"].fillna("").str.lower()
    positions = "\n".join([
        "| | Number | What it usually is |",
        "|---|---:|---|",
        f"| Comment, no file | {int((~with_file).sum()):,} | the whole statement |",
        f"| Short comment (under 300 characters) with a file | {int((with_file & (chars < 300)).sum()):,} | "
        "a cover note (\"please find our position attached\"); the file is the statement |",
        f"| Longer comment with a file | {int((with_file & (chars >= 300)).sum()):,} | "
        "a summary of the file or a statement of its own; the file adds to it |",
        "",
        f"Attached files are mostly position papers written for the consultation (median "
        f"{files['pages'].median():.0f} pages; {names.str.contains(POSITION_LIKE).mean():.0%} of file names say "
        f"\"position\", \"response\", \"Stellungnahme\" and the like, {names.str.contains(REPORT_LIKE).mean():.0%} "
        f"\"report\" or \"study\"), but some are studies, annual reports or annexes. (As of {as_of}.)",
    ])

    home = coverage[coverage["feedback_publication_id"] == coverage["publication_id"]]
    campaigns = (
        f"As of {as_of}: {int(home['in_campaigns'].sum()):,} submissions in campaigns on "
        f"{int((home['in_campaigns'] > 0).sum()):,} publications of written feedback, and "
        f"{int(home['not_published'].sum()):,} feedback counted but not published on "
        f"{int((home['not_published'] > 0).sum()):,} publications (nearly all of it questionnaire campaigns)."
    )
    return {"OVERVIEW": overview, "POSITIONS": positions, "CAMPAIGNS": campaigns}


# Replace the text between each pair of markers.
def rewrite_readme(readme: Path, blocks: dict[str, str]) -> None:
    text = readme.read_text(encoding="utf-8")
    for name, content in blocks.items():
        pattern = re.compile(rf"(<!-- STATS:{name} -->\n).*?(<!-- /STATS:{name} -->)", re.DOTALL)
        if not pattern.search(text):
            print(f"warning: marker STATS:{name} not found in README")
            continue
        text = pattern.sub(lambda m: m.group(1) + content + "\n" + m.group(2), text)
    readme.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=Path.home() / "data/haveyoursay/have-your-say")
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    args = parser.parse_args()
    rewrite_readme(args.readme, compute_blocks(args.dataset))
    print(f"updated {args.readme}")
