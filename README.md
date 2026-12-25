# Installer and platform check

`check.py` and `memory.py` measure what a program can rely on, and `telemetry.py` whether the public package onnxruntime
reports home. They hold no code of any product. The rest is ORBIT's installer, its tests and the
lists they read, published by its owner only to test it on real Linux, Windows and macOS machines, on x86_64 and ARM.
Nothing else of ORBIT is here, and no licence is granted. With Python 3.12 or newer:

    python check.py
    python scripts/orbit/native_check.py --tests-only
