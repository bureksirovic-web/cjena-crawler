"""Classify an exported CAT-2 CSV and print coverage. See --help."""

from __future__ import annotations

import argparse
import csv
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from service.category_classifier import CategoryClassifier, fold


def classla_lemmatizer(model_dir: Path) -> Callable[[str], str]:
    """Load the preinstalled Croatian CLASSLA models once, offline."""
    from importlib import import_module

    classla = import_module("classla")
    pipeline = classla.Pipeline(
        "hr", dir=str(model_dir), processors="tokenize,pos,lemma", use_gpu=False
    )

    def lemmatize(name: str) -> str:
        doc = pipeline(name.lower())
        return " ".join(
            word.lemma or word.text
            for sentence in doc.sentences
            for word in sentence.words
        )

    return lemmatize


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--taxonomy", type=Path, required=True)
    lemma_mode = parser.add_mutually_exclusive_group(required=True)
    lemma_mode.add_argument("--classla-model-dir", type=Path)
    lemma_mode.add_argument("--rules-only", action="store_true")
    parser.add_argument(
        "input",
        type=Path,
        help="Headerless product_id,EAN,display_name,name,retailer_categories CSV",
    )
    parser.add_argument(
        "output", type=Path, help="Output CSV with a category column appended"
    )
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve():
        parser.error("output must be a different file from input")

    taxonomy = yaml.safe_load(args.taxonomy.read_text(encoding="utf-8"))
    lemmatize = (
        classla_lemmatizer(args.classla_model_dir) if args.classla_model_dir else None
    )
    classifier = CategoryClassifier(taxonomy["leaves"], lemmatize)
    total = classified = 0
    with (
        args.input.open(encoding="utf-8", newline="") as source,
        NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=args.output.parent, delete=False
        ) as temp,
    ):
        temp_path = Path(temp.name)
        try:
            writer = csv.writer(temp)
            reader = csv.reader(source, strict=True)
            for row in reader:
                if len(row) != 5:
                    raise ValueError(
                        f"{args.input}:{reader.line_num}: expected five columns"
                    )
                _, _, display, name, categories = row
                leaf = classifier.classify(
                    name if fold(name) else display, categories.split(";")
                )
                writer.writerow([*row, leaf])
                total += 1
                classified += leaf is not None
            temp.close()
            temp_path.replace(args.output)
        finally:
            temp_path.unlink(missing_ok=True)
    print(f"Coverage: {classified}/{total} ({classified / total if total else 0:.2%})")


if __name__ == "__main__":
    main()
