#!/usr/bin/env python
"""Development launcher for MICO360 Doc Toolkit."""
import os
import sys
from pathlib import Path

# Allow running from a source checkout without installation. Never in the
# built app: there this folder is the bundle's library folder, and putting it
# first on sys.path makes OpenCV's loader find its own package again instead of
# its binary ("recursion is detected during loading of cv2") — that broke OCR
# and PDF -> Word in the macOS app.
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:      # a helper for one big file, no window
        from mico360.core.isolate import worker_main
        worker_main()
        os._exit(0)                        # skip library teardown: the job is done
    from mico360.app import main
    sys.exit(main())
