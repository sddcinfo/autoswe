# autoswe

> **Disclaimer: unofficial and unsupported.** Provided for testing and
> evaluation only, on an "AS IS" basis, with no warranty and no support. Not
> affiliated with or endorsed by Dell. See [DISCLAIMER.md](DISCLAIMER.md).

Wiki: https://sddcinfo.github.io/autoswe/


An automated loop that rewrites a Python infrastructure-provisioning codebase into Go, one module at a time, running entirely on an NVIDIA DGX Spark (GB10) with **local Qwen3.6** as the only writer and **Codex GPT-5.5** as the sole independent judge. It iterates each module until a fixed parity matrix passes.

> **Status:** under active development. This README is the operator quickstart for GB10.

## How it works

```
GB10 (NVIDIA DGX Spark, ARM64)

  tmux session 'sddc-rebuild'
    pane 0: orchestrator log
    pane 1: writer transcript
    pane 2: judge verdicts
    pane 3: GPU + translate watch
        |
        v
  writer harness  (Claude Code -> local Qwen3.6 on :8011 via vLLM)
        |
        v
  /loop sddc-rebuild:
    PLAN -> WRITE -> STATIC CHECK -> SANDBOX TEST
         -> MUTATION TEST -> REVIEW (codex) -> DECIDE -> COMMIT + RETRO
        |
        v  (only outbound call)
  Codex  (OpenAI, GPT-5.5)
```

## Operator quickstart

```bash
# one-time
mise install # picks up .mise.toml pins (runtime tooling; no Go)
ln -sf "$PWD/scripts/autoswe.py" ~/.local/bin/autoswe # operator TUI (Python; no Go binary)
autoswe install # systemd user units + git hooks + tmux setup

# bring up the loop
autoswe start # supervised; first 3 iterations must be human-watched
autoswe attach # tmux -CC attach -t sddc-rebuild
autoswe status # current state + parity progress + active guards

# when ready
autoswe enable-autonomous # uncapped autonomy; pause sentinels + translate-watch still enforced

# operator controls (always work, even if harness is wedged)
autoswe pause # soft pause - finishes current vertex
autoswe pause --hard # incident stop - denies every subagent call
autoswe resume # remove sentinels, loop wakes within 60s

# publication (human-gated)
autoswe publish-check # local redaction dry-run, never pushes
autoswe publish approve --head <sha>
autoswe publish # the actual visibility flip
```

## Repo structure

See [AGENTS.md](./AGENTS.md) for the canonical agent contract and full layout.

## License

Apache 2.0.
