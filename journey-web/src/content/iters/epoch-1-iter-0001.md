---
iter: 1
epoch: 1
slug: epoch-1-iter-0001
module: null
outcome: IN_PROGRESS
startedAtIso: ''
startedAtDisplay: ''
endedAtIso: ''
endedAtDisplay: ''
wallDisplay: 32m 21s
qwenTokens: 125961
codexCalls: 0
codexTokens: 0
wedges: 0
revisionCount: 0
files: 8
privacy: raw
generatedIso: '2026-06-16T00:41:57+00:00'
---

# iter-1 - `?` - **IN_PROGRESS**

_Wall time: 1941s_
_Qwen tokens: 125,961_
_Codex calls: 0_

## PLAN.md (planner output)

```markdown
# PLAN - internal/domain/node - iter 0001

## Scope of this iteration
Establish the pure-domain `Node` value type, the only non-`n/a` live module in the
parity matrix's first wave. Two cells flip RED to GREEN this iteration:
`config-compat` (the `Node` JSON shape round-trips a `nodes.json` entry byte-for-byte
against the Python `dataclasses.asdict` output) and `failure-handling` (the Go
`ResolveNodes` preserves the Python `resolve_nodes` contract, including its
no-match fallback, and a typed `ConfigError` analogue carries operator-visible
messages). This is a single deliverable: one pure-domain package, no I/O, no
external state, plus the two named integration evidence tests.

## What the Python baseline actually defines (ground truth: src/sddc/config.py)
- `class Node` (dataclass) with 11 fields, in this order:
  `hostname, console_ip, console_mac, os_ip, os_mac, os_hostname, storage_ip,
  storage_mac, boot_disk, boot_disk_id, ceph_ip`. Only `hostname` and `console_ip`
  are required; the rest default to `""`. `to_dict()` returns `asdict(self)` (a flat
  dict keyed by the snake_case field names).
- `resolve_nodes(identifiers, all_nodes)`: for each identifier (stripped), match the
  first node whose `hostname`, `os_hostname`, or `console_ip` equals it; on no match,
  append a minimal `Node(hostname=ident, console_ip=ident)`. Never raises.
- `class ConfigError(Exception)`: raised by the *I/O* loaders (`load_nodes`,
  `load_credentials`, cluster loaders) when files are missing or unparseable.

## Layering decision (hexagonal): what belongs in this domain package
IN scope (pure domain, no I/O):
- The `Node` value type + its JSON contract (config-compat round-trip).
- `ResolveNodes` (a pure list/string operation, no filesystem).
- A typed domain error so the I/O layer (a later `internal/adapters`/`internal/app`
  module) can wrap a single canonical error value; this is what `failure-handling`
  parity tests assert against without pulling file I/O into the domain.

OUT of scope (these are adapter/app concerns, NOT pure-domain types - deferred):
- `load_nodes`, `load_credentials`, `load_truenas_config`, the cluster loaders,
  `dap_host_records`, `dap_registry_ca_b64`. They do filesystem/credential/env I/O.
  Putting them here would violate "no I/O in domain" (code-quality hexagonal floor)
  and they map to later matrix modules (adapters/app), not `internal/domain/node`.
- `BMC` and `NetworkAddr` types named in the matrix description. The Python source
  has no such types; the live cells do not require them. Adding them now is
  premature abstraction (YAGNI) - introduce when a concrete caller appears.

## Files I will create or modify
- `internal/domain/node/node.go` (new) - the `Node` value type with snake_case JSON
  tags matching `asdict` keys, `ResolveNodes`, and `ResolveOptions`-free signature
  `ResolveNodes(identifiers []string, all []Node) []Node`. No I/O, no context (no I/O
  to cancel). ~90 LOC, well under the 1000-line cap.
- `internal/domain/node/errors.go` (new) - `ConfigError` as a typed error
  (`type ConfigError struct{ Op, Path, msg string }` with `Error()` and an `Unwrap`-
  friendly sentinel `ErrConfig`) so callers can `errors.Is(err, node.ErrConfig)` and
  the operator-visible message parity is testable. ~35 LOC.
- `internal/domain/node/doc.go` (new) - one-paragraph package doc (hexagonal: this is
  a pure value-type package, no ports, no adapters).
- `internal/domain/node/node_test.go` (new) - package unit tests (mutation-score
  surface): `ResolveNodes` match-by-hostname / match-by-os_hostname / match-by-
  console_ip / no-match-fallback / whitespace-trim / empty-input; `Node` JSON marshal
  field-name + default-empty-string coverage; `ConfigError.Error()` message shape.
- `internal/domain/node/errors_test.go` (new) - `errors.Is`/`errors.As` behavior and
  `%w` wrap-unwrap on `ConfigError`.
- `test/integration/node_parity_test.go` (new, `//go:build integration`,
  `package integration`) - the two REQUIRED cell-flip evidence tests (see Test plan).

## Types / functions / interfaces I will add
- `type Node struct { ... }` in `internal/domain/node` - the value type; 11 fields
  with `json:"hostname"`, `json:"console_ip"`, ... snake_case tags so a marshaled
  `Node` is key-compatible with the Python `asdict` dict (config-compat). No methods
  needed beyond what `encoding/json` provides; `to_dict` is replaced by stdlib
  `json.Marshal` (NOT reinventing a serializer).
- `func ResolveNodes(identifiers []string, all []Node) []Node` in `internal/domain/node`
  - port of `resolve_nodes`. Pure; returns a new slice; preserves order; fallback to
  `Node{Hostname: id, ConsoleIP: id}` on no match. Why: `failure-handling` parity (the
  no-match path is an operator-visible behavior, not an error).
- `type ConfigError struct { Op, Path, Msg string }` + `func (e *ConfigError) Error() string`
  + `var ErrConfig = errors.New("config error")` + `(e *ConfigError) Unwrap() error`
  returning `ErrConfig`, in `internal/domain/node` - the canonical domain error the
  later I/O layer wraps. Why: `failure-handling` parity wants the Python `ConfigError`
  messages preserved (`"nodes file not found at <path>"`, etc.); making it a typed Go
  error with `errors.Is` support is the idiomatic equivalent.
- (NOT introducing any interface here; this is a leaf value-type package with one
  concrete type and free functions. An interface would be YAGNI - no second
  implementation, no port boundary at this layer.)
... (truncated, 49 more lines)
```

## Files writer produced

- `internal/domain/node/doc.go`
- `internal/domain/node/errors.go`
- `internal/domain/node/errors_test.go`
- `internal/domain/node/node.go`
- `internal/domain/node/node_test.go`
- `test/golden/doc.go`
- `test/integration/doc.go`
- `test/integration/node_parity_test.go`

## Data completeness

- Note: no transcripts found for this iter

---
_Synthesized from runtime artifacts; complements operator/retro narrative at `../iter-1.md` (if present)._


