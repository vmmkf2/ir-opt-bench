# ir-opt-bench
A collection of LLVM IR samples and scripts for testing and evaluating
compiler optimizations.

## tests/lightos

A reproduce archive of an OpenHarmony LiteOS-A kernel build
(`qemu_small_system_demo`, armv7 `cortex-a7`, soft-fp): the entire kernel
as LLVM bitcode `.a` libraries plus linker scripts and the lld response
file (`repro/response.txt`, rewritten to the archive's own `lib/` layout;
original toolchain: OHOS LLD 15.0.4 per `repro/version.txt`).

```bash
# link the kernel (builds the no-plugin control + the plugin-injected
# treated link, prints size metrics):
python3 tests/lightos/liteos-kernel.py pass-plugin.so -v '{"opt": "..."}'
```

`tests/lightos/liteos-kernel.py` copies `tests/lightos/repro` and links the
kernel with lld (full LTO) — treated output `<workdir>/repro/liteos`
(ELF32 little-endian ARM), the no-plugin control is linked once into the
persistent dir. Boot-test and check-plugin products live under the
gitignored `out/`; the check plugin keeps its own trees under the
verify pipeline's `--workdir`. Plugin-less links verified with lld 15,
19 and 21; lld 23 lowers some ARM unaligned accesses to
`__aeabi_uread4`, which the archived clang-15 `libclang_rt.builtins.a`
predates — append a newer arm builtins archive as an extra lld argument
to link with it.

`run_and_test.sh` checks the linked kernel is workable end-to-end: it
boots it under QEMU (`-M virt`, kernel as `-bios` raw image, emmc flash
on virtio-blk built from an OpenHarmony rootfs, `$OHOS_DIR` default
`~/openharmony`; `MMC_IMG` reuses a prebuilt image), waits for the
`OHOS:/$` shell prompt, runs `ls` and exits 0 only when both the prompt
and the rootfs listing appear (console log: `out/lightos/boot_console.log`).

## tests/lightos/liteos-kernel.py — verify_reduced_optimizations.py check plugin

A `--check` plugin (protocol v1) for souper's
`utils/verify_reduced_optimizations.py` that rebuilds the kernel with a
pass plugin under test injected at LINK time and measures the result.
The pipeline hands the check TWO paths in the request: `workdir`
(per-run scratch) and `persistent-workdir`
(`<root>/persistent/liteos-kernel/`, surviving across entries and runs;
standalone runs fall back to `<workdir>/persistent`). Layout:

    <persistent>/liteos-reference/
      repro/              pristine copy of tests/lightos/repro   [once]
      lightos-reference   the no-plugin control kernel            [once]
      reference.stamp     {response-sha256, lld} — a mismatch
                          (response.txt edited, another linker)
                          rebuilds the reference automatically
    <workdir>/repro/      fresh copy of the reference repro tree  [per run]
    <workdir>/repro/liteos + liteos.map — the treated link's output

The treated link runs inside the workdir copy:
`ld.lld @response.txt --lto-newpm-passes=lto<Oz> --load-pass-plugin=…
-o liteos`, and the control is the same command minus the plugin flag,
linked once — the treated/control difference is exactly one flag, so
the diff isolates the pass exactly. Clear the persistent dir (or the
whole `--workdir` root) and everything rebuilds from the pristine repo.
`-v` (the pipeline's own `-v`, forwarded in the check request) echoes
every executed command and reports the reference as found (hit) or
built/stale (miss). The pass runs INSIDE the LTO pipeline through the
plugin's PassBuilder extension point — `Peephole` (mid-pipeline,
interleaved with the optimizer's own cleanup rounds; registered in
souper's `tools/pass-generator/src/template.cpp`, with a `DCEPass`
paired after every matcher round INSIDE the plugin — a replaced root
whose uses hit zero dies immediately, later rounds fire only on live
users; final-round EPs were measured and removed: their fires all hit
`uses=0` dead roots and change the kernel by zero bytes, see souper's
AGENTS.md). The mid-pipeline placement also makes the
CallSiteSplitting hazard structurally impossible: replacements land
while the optimizer still runs its own cleanups
(the earlier `+72` regression came from running the pass
BEFORE the link). Metrics: `fires`
(from the link's stderr; ThinLTO backend threads may interleave the
`souper-matcher-fired-hash=` lines, so the count is informational),
`kernel-bytes`, `kernel-bytes-diff` (treated minus control; negative =
smaller), where size means the `.text + .rodata` section sizes
(`llvm-size -A`) — the code+constants footprint; whole-file size is
dominated by `.symtab`/`.strtab`/`.debug_*` and moves with symbol-table
churn, not code changes. Status `pass` only when the kernel links AND
the kernel did not grow: `kernel-bytes-diff <= max-diff` (ARGS
`"max-diff": N`, default 0 — any inflation fails). The size gate is the
acceptance gate for a size-oriented peephole pipeline because the
discovery-time cost check is function-local: a locally smaller (or
neutral) replacement can still inflate the full link by flipping global
LTO heuristics. The QEMU boot stage is temporarily disabled (commented
out in the script). ARGS is a JSON object — `opt` (toolchain ANCHOR;
opt itself is never run — `ld.lld` and `llvm-size` resolve next to it),
`lld`, `repo`, `max-diff`; standalone:
`python3 tests/lightos/liteos-kernel.py SouperCombine.so -v '{"opt": "..."}'`
(`-v` — also forwarded from the verify pipeline's own `-v` in the check
request — echoes every command the check executes: the reference
cache hit, the `ld.lld @response.txt -o liteos` links and the
`llvm-size -A` calls, then a summary block: fires, both measured
sizes (.text/.rodata), the diff + size-gate verdict, and the
binary-identity check — whole-file sha256 of treated vs reference with
`binary-changed: yes|no` (also a 0/1 `binary-changed` metric, both shas
in details). With a do-nothing plugin the treated kernel must come out
bit-identical to the reference (changed=no, diff=0, fires=0) — that
isolates the comparison to the plugin's effect alone).
`lld` resolution prefers an `ld.lld` installed next to `opt` — an ABI
MATCH is required because the linker loads the plugin (the distro
`ld.lld-<major>` dies with `undefined symbol: EnableABIBreakingChecks`;
souper's `build_deps.sh` builds `lld` alongside `clang`).

```bash
python3 utils/verify_reduced_optimizations.py reduced.yaml \
  --workdir verify-results --timeout 30m \
  --check "$PWD/third_party/ir-opt-bench/tests/lightos/liteos-kernel.py" \
  --combined-check
```

Measured (entry `0168205f720810d3`, the guarded-phi collapse): fires=16
— the LTO pipeline exposes inlined copies of the pattern a per-member
opt never sees — kernel-bytes-diff=-48, all checks pass, and a full
check run costs ~7s.

### Link pipeline: the name form lto<Oz>

The check passes `--lto-newpm-passes=lto<Oz>` on the lld command line —
the NAME form, not an expanded flat pass list, because extension-point
callbacks only fire when PassBuilder *builds* a default pipeline by name
(`buildLTODefaultPipeline`; lld's backend parses
`--lto-newpm-passes` through the same `parsePassPipeline`,
`LTOBackend.cpp:324`): with a flat list the plugin would silently never
run. Passing it after `@response.txt` also makes the CLI occurrence win
over whatever the response file carries (last one takes effect), so the
pipeline is pinned by the check regardless of response edits.
`tests/lightos/repro/response.txt` carries NO pipeline override (it is
the verbatim OHOS link command); a manual plugin-less link therefore
uses lld's default LTO pipeline — pass the same flag manually
for an Oz link. The name form mirrors the stock upstream build, which
compiles the kernel with `clang -Oz -flto=thin` and ThinLTO-links with
`ld.lld` — verified in upstream `kernel_liteos_a`: `Kconfig` defaults
`COMPILE_OPTIMIZE`/`COMPILE_OPTIMIZE_SIZE`/`COMPILE_LTO` all to `y`,
and `tools/build/mk/los_config.mk` maps clang+OPTIMIZE_SIZE to `-Oz`
and COMPILE_LTO to `-flto=thin` (the effective product `.config`
confirms all three).

History: the earlier per-member-opt check mode used an expanded
`lto<Oz>` text with the single element
`function<eager-inv>(callsite-splitting),` removed — running the pass
before the link let the link's CallSiteSplitting split a collapsed call
into two, cancelling the inliner's single-use `LastCallToStaticBonus`
(+72 bytes; `-mllvm
-callsite-splitting-duplication-threshold=0` cannot help: the
duplication-cost loop only sees instructions before the call, and the
collapse leaves none). With link-time injection the late rounds cannot
hit that mechanism at all, so the split stays and the override is gone.
The check never flattens the archive (the per-member-opt mode's
flatten/restore machinery was removed along with `build.sh`) — it
links straight from a copy of `tests/lightos/repro`, so editing the
repo's `response.txt` takes effect on the next run (the reference
stamp's sha256 guard rebuilds the control automatically).

## tools/dump_pass

An LLVM pass plugin (moved out of souper) that dumps, per function, the
IR at a PassBuilder extension point — typically the Peephole EP the
link-time matcher runs at, i.e. each function's state after the FPM
prefix passes (SROA/EarlyCSE/InstCombine/...) and before the matcher.
One content-addressed `.ll` file per distinct function state, directly
runnable with souper; a whole-module dump cannot represent this view.

```bash
cmake -S tools/dump_pass -B build-dump-pass -G Ninja \
      -DDUMP_PASS_EXTENSION_POINT=Peephole \
      -DDUMP_PASS_DIR=/tmp/dump-pass-ir          # both options REQUIRED; LLVM from llvm-config on PATH
cmake --build build-dump-pass                   # -> build-dump-pass/libdumpPass-Peephole.so
```

Output directory: `DUMP_PASS_DIR` env var, falling back to the baked
`-DDUMP_PASS_DIR=...` default. Must be built against the SAME LLVM the
loading tool (ld.lld/opt) uses. See `tools/dump_pass/AGENTS.md` for
extension points, output format and limitations.
