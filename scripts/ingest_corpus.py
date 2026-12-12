"""Validate a verifier-attested JSON corpus and write the approved deployment input."""
import argparse
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.verified_corpus import load_verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("submission", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    corpus = load_verified(args.submission)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as file:
        temporary = Path(file.name)
        file.write(corpus.model_dump_json(indent=2) + "\n")
    try:
        os.replace(temporary, args.output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Accepted {len(corpus.clauses)} clause versions.")


if __name__ == "__main__":
    main()
