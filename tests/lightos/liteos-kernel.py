#!/usr/bin/env python3
"""LiteOS-A kernel check plugin (verify_reduced_optimizations.py protocol v1).

Rebuilds the LiteOS kernel with the pass plugin injected at LINK time and
boots it under QEMU. The verify pipeline hands the check TWO paths
(standalone runs derive both from the single workdir):

    request["workdir"]            per-run scratch (one peephole set):
                                     repro/   fresh copy of the pristine
                                              repro tree (7.8 MB)
                                     liteos + liteos.map  the treated link
    request["persistent-workdir"] the check's private space that survives
                                  across entries and runs:
                                     liteos-reference/repro/  pristine
                                         copy of tests/lightos/repro
                                     liteos-reference/lightos-reference
                                         the no-plugin control kernel
                                     liteos-reference/reference.stamp
                                         {response-sha256, lld} -- a
                                         mismatch rebuilds everything

Flow: ensure the reference (build once, reuse its size on every run;
clear the persistent dir = rebuild from the pristine repo) -> copy the
reference repro tree into the workdir -> link with lld +
--load-pass-plugin (the pass runs INSIDE the LTO pipeline through the
plugin's PassBuilder extension points) -> boot under QEMU and run `ls`
(tests/lightos/run_and_test.sh; the boot stage is temporarily disabled).

The treated and control links differ by exactly the one
--load-pass-plugin flag. The plugin registers through the Peephole
extension point (souper's
tools/pass-generator/src/template.cpp), so the
matcher runs mid-pipeline, interleaved with the optimizer's own
cleanup rounds, with a DCEPass paired after every matcher round inside
the plugin (dead roots die immediately; later rounds fire only on live
users). Final-round EPs (FullLinkTimeOptimizationLast, OptimizerLast)
were measured and removed: their fires all hit uses=0 dead roots and
change the kernel by zero bytes (see souper's AGENTS.md).
Mid-pipeline placement also keeps a replacement from flipping the
inliner's single-use LastCallToStaticBonus (running the pass BEFORE the
link once did: the link's CallSiteSplitting split a collapsed call into
two, cancelling the bonus and growing the kernel +72 bytes).

The pass plugin under test arrives in the request ("plugin": the compiled
.so, built against the pipeline's LLVM). ARGS is a JSON object:

    {
      "opt":     "path/to/opt",        # toolchain ANCHOR (opt itself is
                                        # never run): ld.lld and llvm-size
                                        # are resolved next to it; default:
                                        # sibling of the request's
                                        # llvm_config, else opt on PATH
      "lld":     "path/to/ld.lld",     # default: ld.lld next to opt -- an
                                        # ABI MATCH is required (the linker
                                        # loads the plugin; the distro
                                        # ld.lld of the same major dies
                                        # with "undefined symbol:
                                        # EnableABIBreakingChecks")
      "repo":    "path/to/ir-opt-bench",   # default: this file's ../..
      "ohos-dir": "path/to/openharmony",   # boot flash rootfs source
      "mmc":     "path/to/mmc.img",    # prebuilt boot flash image
      "boot":    true,                # boot the kernel (false: link only)
      "max-diff": 0                   # size gate: fail when kernel-bytes-diff
                                         # exceeds this (default 0: any growth
                                         # fails). Locally-profitable
                                         # replacements can still inflate the
                                         # link (global -O2 LTO heuristic
                                         # flips), so the kernel measurement
                                         # is the acceptance gate.
    }

The link command carries two extra lld flags after @response.txt (a CLI
occurrence overrides the same option inside the file):
--lto-newpm-passes=lto<Oz> — the NAME form, because extension-point
callbacks only fire when PassBuilder BUILDS a default pipeline by name,
never for an explicit flat pass list (with a flat list the plugin would
silently never run) — and, for the treated link only,
--load-pass-plugin=<plugin>. response.txt itself is used verbatim.

Response metrics (flat str->number; the pipeline sums them across entries):
    fires             pass fire events on the link's stderr
                      (souper-matcher-fired-hash= lines; ThinLTO backend
                      threads may interleave the lines, so the count is
                      informational -- the size gate decides)
    kernel-bytes      .text + .rodata section sizes of the linked kernel
                      (llvm-size -A) -- the code+constants footprint; the
                      whole-file size is dominated by .symtab/.strtab/
                      .debug_* and moves with symbol-table churn, not code
    kernel-bytes-diff treated minus control (.text + .rodata; negative =
                      smaller). The control is the SAME link WITHOUT
                      --load-pass-plugin, built once into the persistent
                      dir (guarded by reference.stamp: editing
                      response.txt or switching lld rebuilds it) and its
                      size is reused on every run.
    func-bytes       DIAGNOSTIC, no gate: sum of the defined function
                      symbol sizes of the linked kernel (llvm-nm -S, text
                      symbols t/T). Unlike section sizes this excludes
                      inter-fragment alignment padding, so it sees code
                      shrinks the section metric cannot: a real -4-byte
                      win absorbed as +4 padding before an 8-byte-aligned
                      neighbor reads kernel-bytes-diff=0 while func-bytes
                      shows -4 (observed on the 5ddb230fd68ae9af peephole
                      -- DiskPartAllocate 0xb4 -> 0xb0, .text unchanged).
    func-bytes-diff  treated minus control function symbol bytes
                      (negative = smaller). None/absent when llvm-nm
                      fails (diagnostic only -- the run never fails on
                      it; the size gate stays on kernel-bytes-diff).
    binary-changed   1 if the treated kernel's whole-file sha256 differs
                      from the reference's (details carries both shas);
                      with a do-nothing plugin it must be 0 -- bit-
                      identical binaries prove the size diff measures
                      ONLY the plugin, never lld/other-pass noise.
The reference is pre-built at pipeline setup (run() ensures it lazily
too; -v reports whether it was found or built). Status is "pass" iff
the kernel linked AND the kernel did not grow (kernel-bytes-diff <=
"max-diff", default 0): the shipped peepholes exist to shrink code, and
only the full link sees global effects (inlining decisions) that the
discovery-time function-local cost gate cannot.

Standalone (same response JSON; -v echoes the executed commands, like
the verify pipeline's -v which is forwarded in the request):
    python3 liteos-kernel.py <pass-plugin.so> [-v] ['<args-json>']
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent  # tests/lightos/

FIRED_HASH_RE = re.compile(r"souper-matcher-fired-hash=([0-9a-f]+)")


def _progress(request, label):
    path = request.get("progress")
    if path:
        try:
            Path(path).write_text(label + "\n")
        except OSError:
            pass


def _parse_args(request):
    raw = (request.get("args") or "").strip() or "{}"
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"ARGS must be a JSON object: {exc}")
    if not isinstance(cfg, dict):
        raise SystemExit("ARGS must be a JSON object")
    return cfg


def _repo(cfg):
    return Path(cfg.get("repo") or SCRIPT_DIR.parent.parent).resolve()


def _resolve_opt(request, cfg):
    opt = cfg.get("opt")
    if opt:
        return shutil.which(opt) or opt
    llvm_config = (request.get("tools") or {}).get("llvm_config")
    if llvm_config:
        candidate = Path(llvm_config).parent / "opt"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("opt")
    if found:
        return found
    raise SystemExit("no opt found: set ARGS {\"opt\": ...}")


def _tool_major(tool):
    out = subprocess.run([tool, "--version"], capture_output=True, text=True)
    m = re.search(r"LLVM version (\d+)\.", out.stdout + out.stderr)
    return int(m.group(1)) if m else None


def _resolve_lld(cfg, opt):
    lld = cfg.get("lld") or os.environ.get("LLD")
    if lld:
        return shutil.which(lld) or lld
    # The linker loads the pass plugin at link time, and a plugin built
    # against opt's LLVM can only be loaded by an ABI-matching lld (the
    # distro ld.lld of the same major dies with "undefined symbol:
    # EnableABIBreakingChecks"), so prefer the one installed next to opt.
    candidate = Path(opt).parent / "ld.lld"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    major = _tool_major(opt)
    candidates = []
    if major:
        candidates += [f"ld.lld-{major}", f"/usr/lib/llvm-{major}/bin/ld.lld"]
    candidates.append("ld.lld")
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    raise SystemExit("no ld.lld found: set ARGS {\"lld\": ...}")


def _print_cmd(request, cmd, cwd=None):
    """-v from the verify pipeline (request["verbose"]): echo every command
    this check executes, shell-replayable."""
    if request and request.get("verbose"):
        line = "liteos-kernel: $ " + " ".join(str(c) for c in cmd)
        if cwd:
            line += f"    # cwd: {cwd}"
        print(line, file=sys.stderr, flush=True)


def _persistent_dir(request):
    """The check's private persistent space. The verify pipeline passes
    <root>/persistent/<check-name>/ in the request; a standalone run
    (no pipeline) falls back to <workdir>/persistent -- explicit, and
    still fully inside the caller-given workdir."""
    return Path(request.get("persistent-workdir")
                or Path(request["workdir"]) / "persistent")


def _link(cwd, lld, request=None, plugin=None):
    """Link the kernel inside a repro-tree copy (cwd). lld writes liteos
    and liteos.map into cwd -- response.txt's --Map liteos.map lands
    there too -- so every link OWNS its tree and parallel runs never
    collide. Two flags ride on the command line after @response.txt (a
    CLI occurrence overrides the same option inside the file, last wins):
      --lto-newpm-passes=lto<Oz>   the NAME form -- extension points only
                                   fire when PassBuilder BUILDS a default
                                   pipeline by name, never for an explicit
                                   flat pass list; the CLI occurrence also
                                   pins the pipeline regardless of what
                                   response.txt carries
      --load-pass-plugin=<plugin>  treated link only (plugin=None is the
                                   control link) -- the plugin registers
                                   the Peephole EP (matcher + paired
                                   DCE) and runs inside the LTO pipeline
    """
    cmd = [lld, "@response.txt", "--lto-newpm-passes=lto<Oz>"]
    if plugin:
        cmd.append(f"--load-pass-plugin={Path(plugin).resolve()}")
    cmd += ["-o", "liteos"]
    _print_cmd(request, cmd, cwd=cwd)
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def _ensure_reference(request, repo, lld):
    """The no-plugin control kernel, built ONCE into the persistent dir
    and reused by every run:

        <persistent>/liteos-reference/
            repro/              pristine copy of tests/lightos/repro
            lightos-reference   the control kernel (the same link flags
                                minus --load-pass-plugin)
            reference.stamp     {"response-sha256", "lld"}

    A stamp mismatch (response.txt edited, another lld) or a missing
    piece rebuilds the whole directory. The build is atomic: everything
    is assembled in a pid-suffixed sibling and directory-renamed into
    place, so a lazy parallel first-build can never expose a half-built
    reference (both builders produce identical content; the last rename
    wins). Returns (repro_src, control_kernel).

    Caveat: a rebuild racing an in-flight copytree from the OLD
    reference can fail that one run with a FileNotFoundError -- retry;
    pipeline setup() pre-builds, making the race unreachable there."""
    ref = _persistent_dir(request) / "liteos-reference"
    src = repo / "tests" / "lightos" / "repro"
    stamp = {"response-sha256": hashlib.sha256(
                (src / "response.txt").read_bytes()).hexdigest(),
             "lld": str(lld)}
    stamp_path = ref / "reference.stamp"
    kernel = ref / "lightos-reference"
    if (ref / "repro" / "response.txt").is_file() and kernel.is_file():
        try:
            cached = json.loads(stamp_path.read_text())
        except (OSError, ValueError):
            cached = None
        if cached == stamp:
            _print_cmd(request,
                       [f"echo reference: found at {ref} (cached)"])
            return ref / "repro", kernel
        why = (", ".join(f"{k} changed" for k in stamp
                         if cached and k in cached
                         and cached[k] != stamp[k])
               or "stamp missing/corrupt")
        print(f"liteos-kernel: reference stale ({why}) -- rebuilding",
              file=sys.stderr, flush=True)
    print("liteos-kernel: building the reference (once, "
          f"cached at {ref})", file=sys.stderr, flush=True)
    tmp = ref.parent / f"liteos-reference.tmp.{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "repro").parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, tmp / "repro")
    proc = _link(tmp / "repro", lld, request, None)
    built = tmp / "repro" / "liteos"
    if proc.returncode != 0 or not built.is_file():
        raise SystemExit(f"reference kernel link failed:\n{proc.stderr[-500:]}")
    os.replace(built, tmp / "lightos-reference")
    (tmp / "repro" / "liteos.map").unlink(missing_ok=True)
    (tmp / "reference.stamp").write_text(json.dumps(stamp, indent=1))
    old = ref.parent / f"liteos-reference.old.{os.getpid()}"
    shutil.rmtree(old, ignore_errors=True)
    if ref.exists():
        os.rename(ref, old)
    os.rename(tmp, ref)
    shutil.rmtree(old, ignore_errors=True)
    return ref / "repro", kernel


def _sha256(path):
    """Whole-file sha256 of a linked kernel -- the binary-identity check:
    with a do-nothing plugin the treated link must be bit-identical to
    the reference (sha ref == sha opt), proving the size diff measures
    ONLY the plugin's effect, never lld/other-pass noise."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_size(binary, opt, request=None):
    """The kernel's code+constants footprint: the sum of the .text and
    .rodata section sizes (llvm-size -A, resolved next to opt). Whole-file
    size is NOT a code-size metric: .symtab/.strtab/.debug_* dwarf it and
    move with symbol-table churn, not with code changes."""
    size = str(Path(opt).parent / "llvm-size")
    if not Path(size).is_file():
        size = "llvm-size"  # fall back to PATH
    cmd = [size, "-A", str(binary)]
    _print_cmd(request, cmd)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"llvm-size failed on {binary}:\n{proc.stderr[-300:]}")
    secs = {}
    for line in proc.stdout.splitlines():
        f = line.split()
        if len(f) >= 3 and f[0] in (".text", ".rodata"):
            try:
                secs[f[0]] = secs.get(f[0], 0) + int(f[1])
            except ValueError:
                pass
    if ".text" not in secs:
        raise SystemExit(f"no .text section found in {binary}")
    return secs.get(".text", 0), secs.get(".rodata", 0)


def _symbol_bytes(binary, opt, request=None):
    """Padding-free code-size diagnostic: the sum of the defined function
    symbol sizes (llvm-nm -S, types t/T). Section sizes -- the real
    footprint the size gate uses -- include the alignment padding between
    fragments, so a genuine code shrink can vanish there (a -4-byte win
    re-absorbed as +4 padding before an 8-byte-aligned neighbor reads
    kernel-bytes-diff=0); the symbol sum sees it. Fail-soft: None on any
    error, so the diagnostic can never fail the check."""
    nm = str(Path(opt).parent / "llvm-nm")
    if not Path(nm).is_file():
        nm = "llvm-nm"  # fall back to PATH
    cmd = [nm, "-S", "--defined-only", str(binary)]
    _print_cmd(request, cmd)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            return None
        total = 0
        for line in proc.stdout.splitlines():
            # sized symbol line: "<addr> <size> <type> <name>"
            f = line.split()
            if len(f) >= 4 and f[2] in ("t", "T"):
                try:
                    total += int(f[1], 16)
                except ValueError:
                    pass
        return total
    except (OSError, subprocess.SubprocessError):
        return None


def run(request):
    try:
        return _run(request)
    except SystemExit as exc:  # bad configuration: fail closed, no crash
        return {"status": "error", "metrics": {},
                "details": {"error": str(exc)}}
    except Exception as exc:  # noqa: BLE001 - report, never crash the pipeline
        return {"status": "error", "metrics": {},
                "details": {"error": f"{type(exc).__name__}: {exc}"}}


def _run(request):
    cfg = _parse_args(request)
    repo = _repo(cfg)
    workdir = Path(request["workdir"])
    workdir.mkdir(parents=True, exist_ok=True)
    details = {"hash": request.get("hash"), "repo": str(repo)}

    opt = _resolve_opt(request, cfg)
    lld = _resolve_lld(cfg, opt)
    details["opt"], details["lld"] = opt, lld

    # 1. the reference (built once into the persistent dir; its size is
    #    the control every run compares against -- see _ensure_reference)
    repro_src, control = _ensure_reference(request, repo, lld)

    # 2. fresh repro copy in the per-run workdir, then the treated link
    #    with the pass plugin loaded (--load-pass-plugin on the lld
    #    command line, see _link); the pass reports its fires on the
    #    link's stderr (in-process LTO backend); ThinLTO backend threads
    #    may interleave errs() lines, so the count is informational --
    #    the size gate decides
    _progress(request, "link")
    repro = workdir / "repro"
    if repro.exists():
        shutil.rmtree(repro)
    shutil.copytree(repro_src, repro)
    proc = _link(repro, lld, request, request["plugin"])
    kernel = repro / "liteos"
    fires = len(FIRED_HASH_RE.findall(proc.stderr + proc.stdout))
    details["link"] = {"returncode": proc.returncode,
                       "stderr": proc.stderr.strip()[-500:],
                       "fires": fires}
    if proc.returncode != 0 or not kernel.is_file():
        return {"status": "fail", "metrics": {}, "details": details}
    text_b, rodata_b = _image_size(kernel, opt, request)
    kernel_bytes = text_b + rodata_b
    details["kernel"] = str(kernel)
    details["kernel-text"] = text_b
    details["kernel-rodata"] = rodata_b

    # 3. the control size: the reference kernel (same link minus the
    #    plugin flag); the diff isolates the plugin (negative = smaller)
    _progress(request, "baseline")
    text_c, rodata_c = _image_size(control, opt, request)
    control_bytes = text_c + rodata_c
    details["kernel-control"] = str(control)
    details["kernel-bytes-control"] = control_bytes
    details["kernel-text-control"] = text_c
    details["kernel-rodata-control"] = rodata_c

    # 4. binary identity: with a no-op plugin the treated kernel must be
    #    bit-identical to the reference, so any size diff measures ONLY
    #    the plugin (never lld/other-pass run-to-run noise)
    sha_b = _sha256(kernel)
    sha_c = _sha256(control)
    changed = sha_b != sha_c
    details["kernel-sha"] = sha_b
    details["kernel-sha-control"] = sha_c
    details["binary-changed"] = changed
    metrics = {"fires": fires,
               "kernel-bytes": kernel_bytes,
               "kernel-bytes-diff": kernel_bytes - control_bytes,
               "binary-changed": int(changed)}

    # 5. padding-free diagnostic (no gate): the function symbol size sum
    #    explains WHY a fired rule did or did not move kernel-bytes -- a
    #    code shrink smaller than the neighborhood alignment granularity
    #    is real here but invisible in the section metric
    func_b = _symbol_bytes(kernel, opt, request)
    func_c = _symbol_bytes(control, opt, request)
    if func_b is not None and func_c is not None:
        details["func-bytes"] = func_b
        details["func-bytes-control"] = func_c
        metrics["func-bytes"] = func_b
        metrics["func-bytes-diff"] = func_b - func_c
    else:
        details["func-bytes-error"] = "llvm-nm failed (diagnostic skipped)"

    # 6. boot the kernel and run `ls` -- temporarily disabled
    # _progress(request, "boot")
    # env = dict(os.environ,
    #            OUT_DIR=str(workdir), KERNEL=str(kernel),
    #            BOOT_TIMEOUT=str(request.get("timeout") or 180),
    #            SNAPSHOT="1")  # parallel runs share the boot flash image
    # mmc = cfg.get("mmc") or str(repo / "out" / "lightos" / "mmc.img")
    # env["MMC_IMG"] = mmc
    # if cfg.get("ohos-dir"):
    #     env["OHOS_DIR"] = cfg["ohos-dir"]
    # boot = subprocess.run(
    #     ["bash", str(repo / "tests" / "lightos" / "run_and_test.sh")],
    #     env=env, capture_output=True, text=True)
    # details["boot"] = {"returncode": boot.returncode,
    #                    "console_log": str(workdir / "boot_console.log"),
    #                    "output": boot.stdout.strip()[-1500:]}
    # status = "pass" if boot.returncode == 0 else "fail"

    # 7. size gate: the peephole set is shipped as a size optimization, so a
    #     kernel that GREW fails the check. A locally-profitable replacement
    #     can still inflate the link: any IR perturbation can flip global
    #     -O2 LTO heuristics (e.g. CallSiteSplitting turning one call into
    #     two and thereby cancelling the inliner's single-use
    #     LastCallToStaticBonus -- observed as +72 bytes from a semantically
    #     neutral phi collapse in OHOS shm.o when the pass ran before the
    #     link). The kernel measurement is the only gate that sees link-time
    #     effects; max-diff relaxes it (e.g. 64 tolerates noise), default 0
    #     = any inflation fails.
    max_diff = int(cfg.get("max-diff", 0))
    size_ok = metrics["kernel-bytes-diff"] <= max_diff
    details["size-gate"] = {"max-diff": max_diff, "ok": size_ok}
    if not size_ok:
        details["size-gate"]["reason"] = (
            f"kernel grew by {metrics['kernel-bytes-diff']} bytes "
            f"(> max-diff {max_diff}); the fired peepholes are a net size "
            f"loss at link time")
    status = "pass" if size_ok else "fail"

    # -v: the run's full data -- fire count, both measured sizes, the
    # diff, the binary-identity verdict and both shas (same information
    # as the response's metrics/details, echoed for the terminal)
    if request.get("verbose"):
        print("liteos-kernel: ----------------------------------------"
              "----------------------",
              file=sys.stderr, flush=True)
        print(f"liteos-kernel: hash={request.get('hash')} "
              f"fires={fires} status={status}",
              file=sys.stderr, flush=True)
        print(f"liteos-kernel: treated:   {kernel_bytes} bytes "
              f"(.text={text_b} .rodata={rodata_b})",
              file=sys.stderr, flush=True)
        print(f"liteos-kernel: reference: {control_bytes} bytes "
              f"(.text={text_c} .rodata={rodata_c})",
              file=sys.stderr, flush=True)
        print(f"liteos-kernel: kernel-bytes-diff={metrics['kernel-bytes-diff']}"
              f" (max-diff={max_diff}, size-gate "
              f"{'ok' if size_ok else 'FAILED'})",
              file=sys.stderr, flush=True)
        if "func-bytes-diff" in metrics:
            print(f"liteos-kernel: func-bytes: treated={metrics['func-bytes']} "
                  f"reference={details['func-bytes-control']} "
                  f"diff={metrics['func-bytes-diff']} (diagnostic, no gate)",
                  file=sys.stderr, flush=True)
        print(f"liteos-kernel: sha treated=  {sha_b}",
              file=sys.stderr, flush=True)
        print(f"liteos-kernel: sha reference={sha_c}",
              file=sys.stderr, flush=True)
        print(f"liteos-kernel: binary-changed={'yes' if changed else 'no'}"
              f" (sha ref {'!=' if changed else '=='} sha opt)",
              file=sys.stderr, flush=True)
    return {"status": status, "metrics": metrics, "details": details}


def setup(request):
    """Validate the configuration once at pipeline startup; die on bad input."""
    cfg = _parse_args(request)
    opt = _resolve_opt(request, cfg)
    lld = _resolve_lld(cfg, opt)
    repo = _repo(cfg)
    response = repo / "tests" / "lightos" / "repro" / "response.txt"
    if not response.is_file():
        raise SystemExit(f"no reproduce archive at {response}")
    # Pre-build the reference before the workers run in parallel, so
    # per-entry runs only ever hit the cache.
    _ensure_reference(request, repo, lld)
    # Boot-test prerequisites -- the boot stage is temporarily disabled.
    # for tool in ("qemu-system-arm", "llvm-objcopy"):
    #     if not shutil.which(tool):
    #         raise SystemExit(f"{tool} not found (needed to boot the kernel)")
    # mmc = cfg.get("mmc")
    # if mmc and not Path(mmc).is_file():
    #     raise SystemExit(f"MMC_IMG not found: {mmc}")
    # if not mmc and not Path(cfg.get("ohos-dir") or
    #                         Path.home() / "openharmony" /
    #                         "out/arm_virt/qemu_small_system_demo/rootfs").is_dir():
    #     raise SystemExit("no OpenHarmony rootfs for the boot flash image "
    #                      "(set ARGS {\"ohos-dir\": ...} or {\"mmc\": ...})")
    print(f"liteos-kernel: setup OK (opt={opt}, lld={lld}, repo={repo})")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    rest = [a for a in sys.argv[2:] if a != "-v"]
    req = {"protocol": 1, "mode": "run", "name": "liteos-kernel",
           "args": rest[0] if rest else "{}",
           "hash": "standalone", "plugin": sys.argv[1],
           "workdir": str(Path.cwd() / "liteos-kernel-work"),
           "fired_hashes": [], "timeout": None, "build_timeout": None,
           "tools": {}, "progress": None,
           "verbose": "-v" in sys.argv[2:]}
    print(json.dumps(run(req), indent=2))
