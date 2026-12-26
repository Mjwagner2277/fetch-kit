#!/usr/bin/env python3
"""Upload the packages saved by download-tarballs.js to an Artifactory npm repository.

Example:
  export ARTIFACTORY_TOKEN='your-access-token'
  python3 upload-tarballs.py --dir ./npm-tarballs \\
    --registry-url https://art.example.com/artifactory/api/npm/npm-local/

Every file is checked against packages.json before the first upload, so missing
or damaged files stop the run. Packages are then uploaded one at a time, without
their lifecycle scripts, private, and publishConfig fields.

Needs only Python 3.9+ and upload-npm-artifactory-bundle.py in the same folder.
Other options, such as --dry-run, --ca-file, and --work-dir, are passed to it.
"""

import argparse
from pathlib import Path
import subprocess
import sys

UPLOADER = Path(__file__).resolve().parent / "upload-npm-artifactory-bundle.py"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=Path("tarballs"),
                        help="Output folder of download-tarballs.js (default: ./tarballs)")
    parser.add_argument("--registry-url", required=True, help="Artifactory npm local repository URL")
    args, extra = parser.parse_known_args()
    if not UPLOADER.is_file():
        parser.error("Copy " + UPLOADER.name + " next to this script")
    if not args.dir.is_dir():
        parser.error("Folder not found: " + str(args.dir))
    return subprocess.call([sys.executable, str(UPLOADER), "--bundle-dir", str(args.dir),
                            "--registry-url", args.registry_url, "--sanitize-scripts", *extra])


if __name__ == "__main__":
    sys.exit(main())
