"""Summarize reported model usage from task diagnostics; this is not a billing ledger."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.settings import get_settings
from app.usage import summarize_usage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-root", type=Path, default=get_settings().storage_root)
    args = parser.parse_args()
    print(json.dumps(summarize_usage(args.storage_root), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
