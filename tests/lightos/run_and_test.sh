#!/usr/bin/env bash

# Boot the linked LiteOS-A kernel under QEMU and check it is workable:
# the kernel must come up to the root shell prompt and the `ls` command
# must list the root filesystem. Prints the ls output and exits 0 only
# when both hold.
#
# Usage:
#   ./run_and_test.sh
# Environment:
#   OUT_DIR        products directory (default: <repo>/out/lightos); other
#                  scripts (e.g. the liteos-kernel check plugin) reuse this
#                  script with OUT_DIR/KERNEL pointing at their own tree
#   KERNEL         kernel ELF to boot (default: $OUT_DIR/repro/liteos; build
#                  one with tests/lightos/liteos-kernel.py and point KERNEL at it)
#   OHOS_DIR       OpenHarmony source tree (default: ~/openharmony); its
#                 out/<product>/rootfs (+userfs) builds the boot flash image
#   MMC_IMG        boot flash image path (default: $OUT_DIR/mmc.img; built
#                 from the rootfs when missing)
#   REBUILD_MMC   set to 1 to force-rebuild the flash image
#   BOOT_TIMEOUT  seconds before killing QEMU (default: 120)
#   SNAPSHOT      set to 1 to run QEMU with -snapshot (discards all guest
#                 writes to the flash image; lets parallel runs share it)
#
# Stages (products under $OUT_DIR unless noted):
#   kernel   the ELF to boot (KERNEL)
#   image    OHOS_Image.bin (llvm-objcopy -O binary)
#   flash    the mmc image (MMC_IMG)
#   console  boot_console.log
#
# The QEMU invocation mirrors the OHOS boot: -M virt -cpu cortex-a7, the
# kernel as -bios raw image, an emmc flash on virtio-blk, rng on virtio.
# Console input is prompt-driven through a FIFO: anything piped before the
# shell starts is swallowed, so the script waits for the OHOS:/$ prompt,
# then feeds a blank warmup line, `ls`, and finally sync + reset
# (-no-reboot makes the reset exit QEMU).

set -euo pipefail

test_dir="$(cd "$(dirname "$0")" && pwd)"
root_dir="$(cd "$test_dir/../.." && pwd)"
out_dir="${OUT_DIR:-$root_dir/out/lightos}"
kernel="${KERNEL:-$out_dir/repro/liteos}"
image="$out_dir/OHOS_Image.bin"
mmc_img="${MMC_IMG:-$out_dir/mmc.img}"
log="$out_dir/boot_console.log"
timeout_s="${BOOT_TIMEOUT:-120}"
mkdir -p "$out_dir"

die() { echo "ERROR: $*" >&2; exit 1; }

# --- kernel + raw boot image ------------------------------------------

if [[ ! -f "$kernel" ]]; then
  die "kernel not found at $kernel (build one with tests/lightos/liteos-kernel.py and set KERNEL)"
fi

objcopy="$(command -v llvm-objcopy || true)"
[[ -n "$objcopy" ]] || die "llvm-objcopy not found"
if [[ ! -f "$image" || "$kernel" -nt "$image" ]]; then
  echo "==> $image (llvm-objcopy -O binary)"
  "$objcopy" -O binary "$kernel" "$image"
fi

# --- boot flash image ---------------------------------------------------

build_mmc() {
  local src="${OHOS_DIR:-$HOME/openharmony}/out/arm_virt/qemu_small_system_demo"
  [[ -d "$src/rootfs" ]] ||
    die "no rootfs at $src/rootfs (OHOS source build needed; set OHOS_DIR or MMC_IMG)"
  command -v mkfs.vfat >/dev/null || die "mkfs.vfat not found (dosfstools)"
  command -v mcopy >/dev/null || die "mcopy not found (mtools)"
  local tmp img_tmp
  tmp="$(mktemp -d)"
  img_tmp="$mmc_img.tmp.$$"
  rm -f "$img_tmp"
  truncate -s 100M "$img_tmp"
  truncate -s 20M "$tmp/rootfs.vfat"
  mkfs.vfat -n root "$tmp/rootfs.vfat" >/dev/null
  mcopy -i "$tmp/rootfs.vfat" -s "$src/rootfs"/* ::
  if [[ -d "$src/userfs" ]]; then
    truncate -s 50M "$tmp/userfs.vfat"
    mkfs.vfat -n user "$tmp/userfs.vfat" >/dev/null
    mcopy -i "$tmp/userfs.vfat" -s "$src/userfs"/* :: || true
    dd if="$tmp/userfs.vfat" of="$img_tmp" conv=notrunc seek=30M \
      oflag=seek_bytes status=none
  fi
  dd if="$tmp/rootfs.vfat" of="$img_tmp" conv=notrunc seek=10M \
    oflag=seek_bytes status=none
  # The kernel scans the command line for the literal "bootargs=" prefix
  # (los_bootargs.c GetBootargs) - without it the rootfs never mounts.
  printf 'bootargs=root=emmc fstype=vfat rootaddr=10M rootsize=20M useraddr=30M usersize=50M\0' >"$tmp/bootargs"
  dd if="$tmp/bootargs" of="$img_tmp" conv=notrunc seek=512k \
    oflag=seek_bytes status=none
  rm -rf "$tmp"
  mv -f "$img_tmp" "$mmc_img"    # atomic: parallel runs may share the path
  echo "==> boot flash image: $mmc_img"
}

if [[ ! -f "$mmc_img" || "${REBUILD_MMC:-}" = 1 ]]; then
  build_mmc
fi
[[ -f "$mmc_img" ]] || die "no flash image at $mmc_img"

# A leftover QEMU keeps the flash image locked; kill it first.
if pgrep -f "qemu-system-ar[m].*$mmc_img" >/dev/null 2>&1; then
  echo "==> killing a leftover QEMU holding $mmc_img"
  pkill -f "qemu-system-ar[m].*$mmc_img" || true
  sleep 1
fi

# --- boot under QEMU ----------------------------------------------------

command -v qemu-system-arm >/dev/null || die "qemu-system-arm not found"
fifo="$(mktemp -u /tmp/lightos-console.XXXXXX)"
mkfifo "$fifo"
exec 3<>"$fifo"

snapshot_args=()
if [[ "${SNAPSHOT:-}" = 1 ]]; then
  snapshot_args+=(-snapshot)
fi

echo "==> booting $image under QEMU (timeout ${timeout_s}s)"
timeout "$timeout_s" \
  qemu-system-arm -M virt,gic-version=2,secure=on -cpu cortex-a7 \
    -smp cpus=1 -m 1G -bios "$image" \
    -global virtio-mmio.force-legacy=false -nographic \
    -drive if=none,file="$mmc_img",format=raw,id=mc \
    -device virtio-blk-device,drive=mc \
    -device virtio-rng-device \
    "${snapshot_args[@]}" \
    -no-reboot <&3 >"$log" 2>&1 &
qemu_pid=$!

# Wait for the root shell prompt (up to the overall deadline).
deadline=$((SECONDS + timeout_s))
until sed 's/\r//g' "$log" 2>/dev/null | grep -q 'OHOS:/\$'; do
  kill -0 "$qemu_pid" 2>/dev/null || break
  ((SECONDS < deadline)) || break
  sleep 2
done

if sed 's/\r//g' "$log" | grep -q 'OHOS:/\$'; then
  printf '\n' >&3        # warmup: the first input line can be swallowed
  sleep 5
  printf 'ls\n' >&3
  # Wait for the rootfs listing to appear.
  for _ in $(seq 1 15); do
    sed 's/\x1b\[[0-9;]*m//g' "$log" 2>/dev/null | grep -qE '(^| )bin.*etc' && break
    kill -0 "$qemu_pid" 2>/dev/null || break
    sleep 2
  done
  printf 'sync\n' >&3
  sleep 3
  printf 'reset\n' >&3
fi

exec 3>&-
wait "$qemu_pid" 2>/dev/null || true

# --- verdict -------------------------------------------------------------

# Normalize: CR echoes and ANSI color escapes.
clean="$(mktemp /tmp/lightos-test-log.XXXXXX)"
sed -e 's/\r//g' -e 's/\x1b\[[0-9;]*m//g' "$log" >"$clean"

prompt="$(grep -c 'OHOS:/\$' "$clean" || true)"
ls_line="$(grep -E '(^| )bin.*etc.*(usr|proc)' "$clean" | head -1 || true)"

echo "------------------------------------------------------------------"
if [[ "$prompt" -eq 0 ]]; then
  echo "FAIL: no shell prompt (OHOS:/$) -- the kernel did not boot"
  tail -20 "$log"
  rm -f "$clean"
  exit 1
fi
echo "boot:  OK (reached the OHOS:/$ shell prompt)"
if [[ -z "$ls_line" ]]; then
  echo "FAIL: ls produced no rootfs listing"
  tail -20 "$log"
  rm -f "$clean"
  exit 1
fi
echo "ls:    OK"
echo "ls output: $ls_line"
echo "full console log: $log"
rm -f "$clean"
exit 0
