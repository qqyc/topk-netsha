"""Build the native selector using GCC or Clang."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
LIBRARY = {"win32": "topk.dll", "darwin": "libtopk.dylib"}.get(
    sys.platform, "libtopk.so"
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cxx", default=os.environ.get("CXX", "g++"))
    args = parser.parse_args()
    directory = ROOT / "build"
    directory.mkdir(exist_ok=True)
    target = directory / LIBRARY
    flags = ["-shared", "-fPIC"]
    if sys.platform == "win32":
        flags = ["-shared", "-static-libgcc", "-static-libstdc++"]
    elif sys.platform == "darwin":
        flags = ["-dynamiclib", "-fPIC"]
    subprocess.run(
        [args.cxx, "-std=c++17", "-O3", "-Wall", "-Wextra", "-pedantic",
         *flags, str(ROOT / "src" / "topk.cpp"), "-o", str(target)],
        check=True,
    )
    print(target)


if __name__ == "__main__":
    main()
