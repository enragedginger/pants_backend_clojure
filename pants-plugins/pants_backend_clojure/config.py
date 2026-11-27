"""Configuration and constants for the Clojure backend.

This module provides centralized configuration and constant values used
throughout the Clojure Pants plugin.
"""

from __future__ import annotations

# Default tool versions (can be overridden via subsystems)
DEFAULT_NREPL_VERSION = "1.4.0"
DEFAULT_REBEL_VERSION = "0.1.4"
DEFAULT_CLJFMT_VERSION = "0.16.2"
DEFAULT_CLJ_KONDO_VERSION = "2026.01.19"

# File extensions
CLOJURE_SOURCE_EXTENSIONS = (".clj", ".cljc")
CLOJURE_TEST_EXTENSIONS = (".clj", ".cljc")

# Test file patterns
CLOJURE_TEST_PATTERNS = ("*_test.clj", "*_test.cljc", "test_*.clj", "test_*.cljc")
