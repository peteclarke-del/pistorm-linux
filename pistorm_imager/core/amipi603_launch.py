"""Runs AmiPi603's card maker from its own folder.

Used as ``python -I amipi603_launch.py FOLDER [--wifi-stdin] ARGS...`` inside
the card maker's private environment. The card maker takes Wi-Fi credentials
as an argument to its ``main`` rather than on its command line, so they are
read from one line of JSON on standard input, which keeps them out of the
process list.
"""
import importlib.util
import json
import sys
from pathlib import Path


def main() -> None:
    folder = Path(sys.argv[1])
    rest = sys.argv[2:]
    wifi = None
    if rest and rest[0] == "--wifi-stdin":
        rest = rest[1:]
        wifi = tuple(json.loads(sys.stdin.readline()))
    sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location(
        "amipi603_mkcard", folder / "amipi603-mkcard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main(rest, wifi=wifi)


if __name__ == "__main__":
    main()
