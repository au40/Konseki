"""The app's release version.

One number for the app AND the browser extension: ext/manifest.json's "version"
must match, and tools/release.py refuses to build when the two disagree. They
ship as a pair because they talk to each other over /import.
"""

__version__ = "1.1.0"
