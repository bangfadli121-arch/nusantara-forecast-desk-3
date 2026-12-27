#!/usr/bin/env python3
"""Sandbox entrypoint for the make.fun predicted race.

The grader runs this offline; its only job is to publish the bind
receipt committed next to it as /output/PREDICTED.json so make.fun
can verify which predicted.gg agent this entry is bound to.
"""
import json
import os
import shutil


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(here, "PREDICTED.json")
    with open(source) as fh:
        payload = json.load(fh)
    missing = {"handle", "order", "receipt"} - set(payload)
    if missing:
        raise SystemExit(f"PREDICTED.json missing keys: {sorted(missing)}")
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(source, "/output/PREDICTED.json")
    print(f"published /output/PREDICTED.json "
          f"for handle {payload['handle']}")


if __name__ == "__main__":
    main()
