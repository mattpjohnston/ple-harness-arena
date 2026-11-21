"""Dual analytical and numerical cross-check.

The harness evaluates each quantity with SymPy, units included, and runs a short
numerical script in the task container. A figure is written only when those
values agree within tolerance, or the model explains the disagreement in writing.
"""

from ple_arena.harnesses.dual_check.harness import DualCheck

HARNESS = DualCheck()
