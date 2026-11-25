# tools/dump_pass

LLVM pass plugin that dumps each function's IR at a PassBuilder extension
point — by default the Peephole EP the link-time matcher
(`SouperCombinePass`) runs at: each function's state after the FPM prefix
passes (SROA/EarlyCSE/InstCombine/...) and before the matcher. The
generated matcher pipeline runs DCE at this point too, so the dump is not
necessarily the matcher's exact input.

## Why per-function files (not whole modules)

The Peephole EP fires inside a per-function FPM. A whole-module snapshot
taken when the round's FIRST function reaches the EP shows every other
function still in its FPM-entry (pre-prefix) state — shapes InstCombine
rewrites before the matcher ever sees them. Rules harvested from such a
dump can never fire in the link (verified on LiteOS tcp_receive). One
file per function represents each function's own instant.

## Build

Standalone CMake, any LLVM >= 15 — it must be the SAME LLVM the loading
tool (ld.lld/opt) uses. Options (cache variables):

| Option | Meaning |
|---|---|
| `DUMP_PASS_EXTENSION_POINT` | REQUIRED — where to dump; one of the values listed below. Configure fails without it or on an unknown value. Output: `libdumpPass-<EP>.so`. |
| `DUMP_PASS_DIR` | REQUIRED — default dump directory baked into the plugin (`DUMP_PASS_DEFAULT_DIR`); configure fails without it. The `DUMP_PASS_DIR` env var overrides it at run time. |
| `LLVM_ROOT` / `LLVM_DIR` | LLVM to build against. Default: the `llvm-config` found on PATH. |

```bash
cmake -S tools/dump_pass -B build-dump-pass -G Ninja \
      -DDUMP_PASS_EXTENSION_POINT=Peephole \
      -DDUMP_PASS_DIR=/tmp/dump-pass-ir
cmake --build build-dump-pass          # -> build-dump-pass/libdumpPass-Peephole.so
```

All extension points — copy one into `-DDUMP_PASS_EXTENSION_POINT=`
(case-insensitive; no Loop EPs, a loop pass sees no whole-function view;
output is always `libdumpPass-<EP>.so`):

```bash
Peephole
ScalarOptimizerLate
VectorizerStart
CGSCCOptimizerLate
PipelineStart
PipelineEarlySimplification
OptimizerEarly
OptimizerLast
FullLinkTimeOptimizationEarly
FullLinkTimeOptimizationLast
```

One cached configuration per build dir: a second extension point needs its
own `-B` dir (e.g. `build-dump-pass-ol` for OptimizerLast).

Which extension points fire depends on the named pipeline the loading
tool builds — measured with the CMake-built plugins on LLVM 19
(`opt -passes=<pipe>`; a dash = the EP is never invoked there):

| EP ↓ / pipeline → | `default<O*>` | `thinlto<O*>` | `lto<O*>` |
|---|---|---|---|
| Peephole | ✓ | ✓ | ✓ (O2/O3/Os/Oz; the O0 and O1 paths return before the Peephole sites) |
| PipelineStart | ✓ | — | — |
| PipelineEarlySimplification, CGSCCOptimizerLate, ScalarOptimizerLate, VectorizerStart, OptimizerEarly, OptimizerLast | ✓ | ✓ | — |
| FullLinkTimeOptimization{Early,Last} | — | — | ✓ |

`--lto-newpm-passes` REPLACES the LTO backend's pipeline with the parsed
string: `lto<Oz>` builds the full-LTO post-link pipeline, which has no
OptimizerLast site — an OptimizerLast build dumps nothing on such links.
Use `thinlto<Oz>` (the ThinLTO post-link pipeline; note it is built with
`ImportSummary=nullptr`, so WPD/type-test lowering differ slightly — fine
for dumping) or the FLTO EPs, which exist exactly for the `lto<>`
pipeline. Peephole's three sites in `lto<O>` are why the LiteOS Peephole
dumps worked with `lto<Oz>`.

Old-LLVM pitfall: a host's libstdc++ dev headers can be newer than the
LLVM's clang can parse (clang 15 + GCC 16 headers → `stl_iterator.h:
member access into incomplete type __normal_iterator`). Configure probes
the LLVM headers with the chosen compiler (compile-only, cached) and
fails with one actionable message; build that variant with the system
`g++` (`-DCMAKE_CXX_COMPILER=g++`) — ABI-safe, the distro LLVM is
libstdc++-built.

Ad hoc (no CMake), with the LLVM exposed on PATH — the EP macro and dump
dir are mandatory here too, no defaults:

```bash
B=$(llvm-config --bindir)
$B/clang++ -std=c++17 -fPIC -shared $(llvm-config --cxxflags) \
    -DDUMP_PASS_EP_PEEPHOLE=1 -DDUMP_PASS_DEFAULT_DIR="/tmp/ep-dumps" \
    tools/dump_pass/dump_pass.cpp -o DumpPass.so \
    $(llvm-config --ldflags --libs core passes support --system-libs)
```

## Config and usage

Output directory = `DUMP_PASS_DIR` env var, falling back to the baked
`DUMP_PASS_DEFAULT_DIR` (mandatory at build time — CMake
`-DDUMP_PASS_DIR`, manual `-DDUMP_PASS_DEFAULT_DIR`; compile fails
without it). The path cannot
ride lld's command line: lld parses `-mllvm` options BEFORE loading pass
plugins, so a plugin cl::opt aborts lld — env var or baked default only.

Example — dump the matcher's view over the LiteOS kernel link:

```bash
cp -r <liteos-reference>/repro /tmp/kdump && cd /tmp/kdump
DUMP_PASS_DIR=/tmp/kdump-ir <ld.lld> @response.txt \
  --lto-newpm-passes='lto<Oz>' \
  --load-pass-plugin=<...>/libdumpPass-Peephole.so -o liteos.dump
```

(Copy the repro first — the link writes into its cwd and response.txt
paths are relative.)

## Output

- One file per distinct function state: `<64-hex SHA-256 of the module
  text>.ll` (name is content; function names live in the IR, not the
  filename). First line is a provenance comment
  (`; dump_pass: r<K> <module>`, not hashed).
- Files are published with an atomic hard link after being written under
  a unique temp name — concurrent linkers sharing the directory never
  overwrite each other (requires hard-link support).
- Each file is a `CloneModule` extraction: the selected function's
  current body, with everything else lowered to external declarations —
  sibling bodies (and their local linkage/personality) dropped, global
  initializers dropped, aliases as plain external symbols. Ifuncs stay
  whole with resolver bodies (LLVM 15's CloneModule predates ifuncs and
  silently drops them; the pass recreates them). Debug metadata is
  cloned. Context is deliberately minimal; verify dumps before replay.
- **Byte-transparent**: a link with the dumper loaded produces output
  identical to the plugin-free control (the extraction is a private
  clone; the live module is never mutated).

## Limitations

- Module/CGSCC-level EPs run through a function adaptor; which EPs fire
  in which pipeline is documented in the Build matrix above (e.g.
  `lto<Oz>` never invokes OptimizerLast; Peephole is not invoked in
  `lto<O1>`); partitions with no live functions dump nothing.
- The EP round counter is keyed by module NAME, never `Module*` — the
  ThinLTO backend recycles module pointers mid-link.
- Dumps carry no global initializers and no sibling bodies (external
  declarations only). A blockaddress inside the dumped body that
  references ANOTHER function's blocks (C never generates one) can still
  render unparseable.
- Load DumpPass.so BEFORE the matcher plugin to dump each function ahead
  of the matcher's visit in the same round (EP callbacks fire in plugin
  load order).
