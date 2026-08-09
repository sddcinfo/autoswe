"""Renderers: turn correlated Iter list + global state into markdown documents.

Each renderer declares its source dependencies explicitly so the cache layer
can invalidate the right output when an upstream source changes.
"""

# Map renderer name → list of source-keys it consumes (for cache invalidation)
RENDERER_SOURCE_DEPS = {
    "summary": ["state", "history", "transcripts", "wedges", "commits"],
    "per_iter": ["history", "transcripts", "wedges", "restarts", "artifacts", "commits"],
    "lessons": ["wedges", "refinements", "bypass_attempts", "external_judge"],
    "cost": ["history", "transcripts"],
    "timeline": ["history", "transcripts", "wedges", "restarts", "commits"],
}
