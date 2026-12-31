#!/bin/bash
# Run only from run_vm.py, in a private fresh Linux temporary directory.
set -euo pipefail
test "$(id -u)" -ne 0
src="$(dirname "$(realpath "$0")")"
mkdir root
mkdir -p root/{dev,sys,run,proc,tmp,var,work,etc/systemd/system,opt,usr/bin,usr/lib,sbin}
chmod 755 root root/{dev,sys,run,proc,tmp,var,etc,etc/systemd,etc/systemd/system,opt,usr,usr/bin,usr/lib,sbin}
chmod 700 root/work
ln -s usr/lib root/lib
ln -s usr/bin root/bin
ln -s /run root/var/run
ln -s /usr/lib/systemd/systemd root/sbin/init
printf '%s\n' 'ID=ubuntu' 'NAME="Ubuntu OmniKeep disposable fixture"' > root/etc/os-release
printf '%s\n' 'root:x:0:0::/:/bin/false' 'lab:x:45000:45000::/work:/bin/false' > root/etc/passwd
printf '%s\n' 'root:x:0:' 'lab:x:45000:' 'tty:x:5:' > root/etc/group
touch root/etc/machine-id
bins=(/usr/lib/systemd/{systemd,systemd-executor} /usr/bin/python3.12 /usr/bin/systemctl)
cp -L --parents "${bins[@]}" root/
ln -s python3.12 root/usr/bin/python3
# Standard library plus the supplied clean dependency directory. No project mount.
cp -R /usr/lib/python3.12 root/usr/lib/
ldd "${bins[@]}" /usr/lib/python3.12/lib-dynload/*.so |
    awk '/=> \// {print $3} /^\s*\/.*ld-linux.* \(/ {print $1}' |
    sort -u | xargs -r cp -L --parents -t root/
cp -L --parents /lib64/ld-linux-x86-64.so.2 root/
cp "$src"/guest.py root/opt/
cp runtime.zip root/opt/
cp -R "$1" root/opt/packages
find "$1" -type f -name '*.so*' -print0 | xargs -0 -r ldd |
    awk '/=> \// {print $3}' | sort -u | xargs -r cp -L --parents -t root/
units=root/etc/systemd/system
cat > "$units/default.target" <<'UNIT'
[Unit]
Description=Isolated OmniKeep guest
Wants=witness.service
UNIT
cat > "$units/witness.service" <<'UNIT'
[Unit]
Description=Test fixture and observer
DefaultDependencies=no


[Service]
User=lab
Group=lab
WorkingDirectory=/work
UMask=0077
NoNewPrivileges=yes
ExecStart=/usr/bin/python3 -E -s -S -B -u /opt/guest.py
StandardOutput=tty
TTYPath=/dev/ttyS0
StandardError=inherit
UNIT
chmod -R a+rX root/usr root/etc root/opt root/lib64
truncate -s 512M disk.img
mkfs.ext4 -q -F -d root disk.img
printf 'set_inode_field /work uid 45000\nset_inode_field /work gid 45000\n' |
    debugfs -w -f - disk.img >/dev/null 2>&1
