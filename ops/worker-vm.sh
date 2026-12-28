#!/usr/bin/env bash
# Create the CI worker VM. Run on the VM host as a member of the libvirt group; needs no root.
#   ops/worker-vm.sh create | destroy
# Sizes: CPUS=8 MEM_GB=32 DISK_GB=300 (thin: the host only stores what the guest has written).
set -euo pipefail
export LIBVIRT_DEFAULT_URI=qemu:///system
name=${NAME:-cci-worker} cpus=${CPUS:-8} mem=${MEM_GB:-32} disk=${DISK_GB:-300} root=20
here=$(cd "$(dirname "$0")" && pwd)
state=${CCI_WORKER_HOME:-$HOME/.local/share/vcts-cci/worker}
base=https://cloud-images.ubuntu.com/releases/noble/release
img=ubuntu-24.04-server-cloudimg-amd64.img

create() {
  virsh dominfo "$name" >/dev/null 2>&1 && { echo "$name already exists"; exit 1; }
  local free_gb; free_gb=$(df -BG --output=avail /var/lib/libvirt | tail -1 | tr -dc 0-9)
  (( free_gb > disk + 100 )) || { echo "only $free_gb GB free; want $disk plus 100 spare"; exit 1; }
  mkdir -p "$state" && chmod 700 "$state" && cd "$state"
  [ -f id_ed25519 ] || ssh-keygen -q -t ed25519 -N '' -C cci-controller -f id_ed25519
  curl -fsS "$base/SHA256SUMS" | grep " \*$img\$" > SHA256
  sha256sum -c SHA256 >/dev/null 2>&1 || curl -sSf --retry 5 -C - -o "$img" "$base/$img"
  sha256sum -c SHA256
  virsh pool-info cci >/dev/null 2>&1 || { virsh pool-define-as cci dir --target /var/lib/libvirt/images/cci; virsh pool-build cci; }
  virsh pool-start cci 2>/dev/null || true
  virsh vol-create-as cci "$name-root.qcow2" "${root}G" --format qcow2
  virsh vol-upload "$name-root.qcow2" "$img" --pool cci
  virsh vol-resize "$name-root.qcow2" "${root}G" --pool cci
  virsh vol-create-as cci "$name-data.qcow2" "$((disk - root))G" --format qcow2
  virsh nwfilter-define "$here/worker-filter.xml"
  sed "s|@KEY@|$(cat id_ed25519.pub)|" "$here/worker-init.yaml" > user-data
  # libvirt's default cache mode measured 84 MB/s in the guest; this measures about 750 and leaves the host's page cache alone.
  local io=bus=virtio,discard=unmap,cache=none,io=native
  # shares=256: a quarter of the default weight, so other work on the host wins when CPU is short.
  virt-install --name "$name" --osinfo ubuntu24.04 --import --noautoconsole --graphics none \
    --vcpus "$cpus" --cpu host-passthrough,disable=svm --memory "$((mem * 1024))" --cputune shares=256 \
    --memballoon model=virtio,freePageReporting=on \
    --disk "vol=cci/$name-root.qcow2,$io" --disk "vol=cci/$name-data.qcow2,$io" \
    --network "network=default,model=virtio,filterref.filter=cci-worker" --rng /dev/urandom \
    --cloud-init "user-data=user-data,network-config=$here/worker-net.yaml,disable=on"
  rm -f user-data
}

destroy() {
  virsh destroy "$name" 2>/dev/null || true
  virsh undefine "$name"
  virsh vol-delete "$name-root.qcow2" --pool cci; virsh vol-delete "$name-data.qcow2" --pool cci
}

case ${1:-} in create|destroy) "$1" ;; *) sed -n 2,5p "$0"; exit 2 ;; esac
