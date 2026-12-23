#!/bin/sh
# The job tests, side by side: each runs in a directory of its own.
cd "$(dirname "$0")" || exit 1
grep -o 'def test_[a-z_]*' test_jobs.py | cut -c5- | xargs -P 4 -I{} python3 test_jobs.py Jobs.{}
