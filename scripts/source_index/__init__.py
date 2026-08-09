"""source_index - build-once metadata index for the autoswe rewrite.

Scans the Python sddcinfo source ONCE into a local sqlite index so the
planner/reviewer/writer get instant, complete grounding instead of wandering
the source tree every iteration. Self-contained on GB10: local Qwen3.6 (not
Anthropic), sqlite (not D1), no external-CLI dependency.

See the internal design notes for the design.
"""
