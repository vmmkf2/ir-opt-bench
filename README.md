# ir-opt-bench

A growing set of end-to-end tests for LLVM IR optimizations: each test
is a real-world build repro plus a check plugin measuring what a pass
actually does to the whole build through dedicated metrics — size
reduction, performance, etc. — depending on the test's goal. Shared
tooling (IR dumping for corpus harvesting) lives in `tools/`. This file
is the map; details live in the per-test and per-tool docs.

## Layout

- `tests/<name>/` — one directory per test: a build repro, a check
  plugin for souper's verification pipeline, and a `README.md` with the
  details. Add new tests the same way.
- `tests/lightos/` — the first test: OpenHarmony LiteOS-A kernel link
  (armv7 `cortex-a7`, LTO). Details: `tests/lightos/README.md`.
- `tools/dump_pass/` — LLVM pass plugin dumping per-function IR at a
  PassBuilder extension point. Details: `tools/dump_pass/AGENTS.md`.

## Main ideas

**End-to-end gate on dedicated metrics.** Every test builds its target
twice — once with a pass plugin injected into the build, once without —
and the two commands differ by exactly one flag, so the diff isolates
the pass. Each test defines its own metrics and acceptance gate (size
reduction, performance, ...). The first test gates on size (`.text +
.rodata`, `max-diff` default 0: the build must succeed AND the target
must not grow) because the discovery-time cost check is function-local:
a locally smaller replacement can still inflate the whole build by
flipping global build heuristics (LTO inlining, dead-code elimination).

**The matcher's view, per function.** A whole-module snapshot cannot
represent what a mid-pipeline matcher sees: each function reaches the
EP in a different state, after the FPM prefix passes. `dump_pass`
writes one content-addressed `.ll` per distinct function state, so the
corpus contains exactly the shapes the matcher can fire on.

**Same-LLVM rule.** A pass plugin must be built against the same LLVM
the loading tool (ld.lld/opt) uses — the loader and the plugin share
the PassBuilder ABI.

## How to run

First test, `lightos` (other tests follow the same shape):

```bash
# link the kernel with a pass plugin, compare against the control:
python3 tests/lightos/liteos-kernel.py SouperCombine.so \
    -v '{"opt": "/path/to/llvm/bin"}'

# as a check inside souper's verification pipeline:
python3 utils/verify_reduced_optimizations.py reduced.yaml \
  --workdir verify-results --timeout 30m \
  --check "$PWD/third_party/ir-opt-bench/tests/lightos/liteos-kernel.py" \
  --combined-check

# build the dumper (extension point and dump dir are REQUIRED):
cmake -S tools/dump_pass -B build-dump-pass -G Ninja \
      -DDUMP_PASS_EXTENSION_POINT=Peephole \
      -DDUMP_PASS_DIR=/tmp/dump-pass-ir
cmake --build build-dump-pass          # -> libdumpPass-Peephole.so

# dump the matcher's view of the kernel link (run inside a copy of the
# repro dir — the link writes into its cwd):
DUMP_PASS_DIR=/tmp/dump-pass-ir ld.lld @response.txt \
    --lto-newpm-passes='lto<Oz>' \
    --load-pass-plugin=../build-dump-pass/libdumpPass-Peephole.so \
    -o liteos.dump
```

Which dump_pass extension points fire in which pipeline
(`default<O*>` / `thinlto<O*>` / `lto<O*>`) — see
`tools/dump_pass/AGENTS.md`.
