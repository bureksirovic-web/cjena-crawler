"""Coverage report for crawler issue #405 (CAT-3 OFF categories_tags -> leaf map).

Joins the headerless categories-20261211/top10k.csv (col 1 = EAN, col 3 = name,
col 4 = retailer_category) to the Open Food Facts dump on EAN, then runs the
production scripts.ai0.category_batch.Classifier over the joined rows and
reports outcomes against two denominators:
  * all 10,000 top10k rows;
  * the subset that actually carries non-empty OFF categories_tags.

Run:  python3 coverage_report.py   (writes coverage_summary.txt next to itself)
"""

import csv
import gzip
import re
import sys
from collections import Counter
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts.ai0.category_batch import OFF_ANCESTORS, Classifier  # noqa: E402

OFF = (
    "/home/tomi/Research/jobs/2026-12-06-cjena-hr/off-data/"
    "en.openfoodfacts.org.products.csv.gz"
)
TOP = "/home/tomi/Research/jobs/2026-12-06-cjena-hr/categories-20261211/top10k.csv"

# Load the production taxonomy and off_map, exactly as run() does.
taxonomy = yaml.safe_load((REPO / "data/taxonomy.yaml").read_text(encoding="utf-8"))
off_map = yaml.safe_load((REPO / "data/off_map.yaml").read_text(encoding="utf-8"))
classifier = Classifier(taxonomy["leaves"], off_map)

# EAN -> categories_tags from the OFF dump (col 'code' -> col 'categories_tags').
ean_tags: dict[str, str] = {}
with gzip.open(OFF, "rt", encoding="utf-8") as f:
    reader = csv.reader(f, delimiter="\t")
    header = next(reader)
    ci, ti = header.index("code"), header.index("categories_tags")
    for row in reader:
        if len(row) > ci:
            ean = row[ci].strip()
            if ean:
                ean_tags[ean] = row[ti].strip() if len(row) > ti else ""


def pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}%" if d else "n/a"


total = 0
joined = 0
tagged = 0
# Outcomes split by whether the row carries any OFF tags at all.
tagged_outcome = Counter()  # assigned / quarantined among tagged rows
tagged_reasons = Counter()
tagged_provenance = Counter()
untagged_assigned = 0
# True unmapped_off drivers: tags that are neither mapped nor known ancestors.
unmapped_driver_freq = Counter()

with open(TOP, newline="", encoding="utf-8", errors="replace") as f:
    for row in csv.reader(f):
        if len(row) < 2:
            continue
        total += 1
        ean = row[1].strip()
        name = row[3] if len(row) > 3 else ""
        retailer = row[4] if len(row) > 4 else ""
        off_tags = ean_tags.get(ean, "")
        if ean in ean_tags:
            joined += 1
        leaf, prov, conf, reason = classifier(name, retailer, off_tags)
        assigned = reason is None
        if off_tags:
            tagged += 1
            tagged_outcome["assigned" if assigned else "quarantined"] += 1
            if assigned:
                tagged_provenance[prov] += 1
            else:
                tagged_reasons[reason] += 1
                if reason == "unmapped_off":
                    tags = {t for t in map(str.strip, re.split(r"[;,]", off_tags)) if t}
                    for t in tags - set(off_map) - OFF_ANCESTORS:
                        unmapped_driver_freq[t] += 1
        elif assigned:
            untagged_assigned += 1

tagged_assigned = tagged_outcome["assigned"]
tagged_quarantined = tagged_outcome["quarantined"]
off_mapped = tagged_provenance["off"]

lines = []
lines.append(f"top10k rows total:              {total}")
lines.append(f"rows joined to an OFF product:   {joined} ({pct(joined, total)})")
lines.append(f"rows with non-empty tags:        {tagged} ({pct(tagged, total)})")
lines.append("")
lines.append("OFF-map coverage (the issue #405 metric):")
lines.append(
    f"  tagged rows assigned via off:  {off_mapped} "
    f"({pct(off_mapped, tagged)} of tagged; {pct(off_mapped, total)} of 10k)"
)
lines.append("")
lines.append("Tagged rows overall:")
lines.append(
    f"  assigned (off or rule):        {tagged_assigned} ({pct(tagged_assigned, tagged)} of tagged)"
)
lines.append(f"    via off:                     {tagged_provenance['off']}")
lines.append(f"    via rule:                    {tagged_provenance['rule']}")
lines.append(
    f"  quarantined:                   {tagged_quarantined} ({pct(tagged_quarantined, tagged)} of tagged)"
)
for reason, count in tagged_reasons.most_common():
    lines.append(f"    {reason}: {count}")
lines.append("")
lines.append(
    f"Untagged rows assigned by rules: {untagged_assigned} ({pct(untagged_assigned, total - tagged)} of untagged)"
)
lines.append("")
lines.append("True unmapped_off drivers (tags neither mapped nor known ancestors):")
for tag, count in unmapped_driver_freq.most_common(20):
    lines.append(f"  {tag}: {count}")

report = "\n".join(lines)
print(report)
(REPO / "evidence" / "cat3-offmap-405" / "coverage_summary.txt").write_text(
    report + "\n", encoding="utf-8"
)
