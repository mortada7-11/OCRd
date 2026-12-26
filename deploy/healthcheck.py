#!/usr/bin/python3
"""Exits with 0 if the URL answers 200, for the health checks of the containers.

/readyz can take 5 seconds, so this waits longer. What is wrong is in the answer.
"""

import sys
import urllib.error
import urllib.request

try:
    with urllib.request.urlopen(sys.argv[1], timeout=9) as reply:
        print(reply.read().decode("utf-8", "replace"))
except urllib.error.HTTPError as error:
    sys.exit(f"{error}: {error.read().decode('utf-8', 'replace')}")
except OSError as error:
    sys.exit(str(error))
