"""Compatibility entry point for the maintained independent-stream BAG extractor."""
from pathlib import Path
import runpy
import sys

EXTRACTOR = Path(__file__).resolve().parents[1] / "extract.py"


def extract_from_bag(input_bag: str, input_metadata: str = None):
    """Accept the legacy metadata argument and use the recorded BAG profiles."""
    bag = Path(input_bag)
    extract = runpy.run_path(str(EXTRACTOR))["extract"]
    return extract(bag, bag.with_name(bag.stem + "_extracted"))


if __name__ == "__main__":
    sys.argv[0] = str(EXTRACTOR)
    runpy.run_path(str(EXTRACTOR), run_name="__main__")
