"""
Lumix G7 Vision — Optional analysis package

Marks the ``lumix_g7.analysis`` namespace that contains RAW decoding and
scientific image-analysis utilities. The subpackage is intentionally kept
lightweight: importing ``lumix_g7.analysis`` does not automatically import
optional dependencies such as ``rawpy`` or ``numpy``.

This design lets the core camera-control package remain usable even when the
analysis extra is not installed. Individual analysis modules load their own
dependencies only when those capabilities are actually requested.

Author: Roberto Moscetti
Version: 0.2.0
"""
