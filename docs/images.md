# mcp-qemu-lab images

Test VMs start from read-only base images in `pool/`, built from the mkosi
recipes in `images/`. Nothing is installed by hand and nothing is exported from
a running VM: to change an image, change the recipe and rebuild.

## The matrix

| Image | Distro | Role | Disk | RAM default | Boots to |
|---|---|---|---|---|---|
| `debian-minimal` | Debian 13 (trixie) | minimal | plain ext4 | 1.5 GB | serial + text login |
| `debian-minimal-luks` | Debian 13 | minimal | LUKS2 root | 2 GB | passphrase prompt, then login |
| `debian-kde` | Debian 13 | KDE Plasma + SDDM | plain ext4 | 4 GB | SDDM login screen |
| `arch-minimal` | Arch Linux (rolling) | minimal | plain ext4 | 1.5 GB | serial + text login |
| `arch-minimal-luks` | Arch Linux | minimal | LUKS2 root | 2 GB | passphrase prompt, then login |
| `arch-kde` | Arch Linux | KDE Plasma + SDDM | plain ext4 | 4 GB | SDDM login screen |
| `debian-minimal-native` | Debian 13, own initrd (initramfs-tools) | minimal | plain ext4 | 1.5 GB | serial + text login |
| `debian-minimal-native-luks` | Debian 13, own initrd + crypttab | minimal | LUKS2 root | 2 GB | passphrase prompt, then login |
| `arch-minimal-native` | Arch Linux, own initrd (mkinitcpio) | minimal | plain ext4 | 1.5 GB | serial + text login |
| `arch-minimal-native-luks` | Arch Linux, own initrd (mkinitcpio, sd-encrypt) | minimal | LUKS2 root | 2 GB | passphrase prompt, then login |

The `-native` images are built on request (`images/build.sh <distro> minimal native [luks]`,
or `qemu-lab images build <distro> minimal --native [--luks]`), not by `all`. See
"Boot chain" below for when you need them.

Every image has:

- **UEFI boot** with systemd-boot and a unified kernel image (UKI). The initrd
  is mkosi's systemd-based initrd, not Debian's initramfs-tools or Arch's
  mkinitcpio (see "Boot chain" below).
- **Serial console** on `ttyS0` (115200 8N1) *and* the screen: kernel messages,
  systemd status, the LUKS prompt and a login getty appear on both.
  `audit=0` keeps the console free of audit spam.
- **Accounts:** `tester` / `tester` (passwordless `sudo`), `root` / `root`.
- **LUKS passphrase:** `qemu-lab-luks` (from `images/luks-passphrase`). LUKS
  images need at least 2 GB of RAM: Argon2id key derivation in the initrd uses
  up to 1 GB, and with 1 GB VMs the unlock is killed by the OOM killer. The
  passphrase is also stored *inside* the encrypted root as
  `/etc/qemu-lab/luks-passphrase` so the guest can resize its open LUKS volume;
  this is fine for public test credentials and must not be copied into real
  images.
- The distribution's package manager, ready to use: `apt` with the trixie,
  trixie-updates and trixie-security sources, or `pacman` with an initialised
  keyring and the worldwide mirror. Agents install the software under test
  with `sudo apt-get install` or `sudo pacman -S` (the VM needs `network=nat`).
- Basic network tools for tests between VMs: `ping`, `curl`, `nc` (OpenBSD netcat).
- TPM 2.0 user space: the TSS libraries and `tpm2-tools` (`tpm2_*` commands). systemd
  needs the libraries to use a TPM at all; without them a VM with `tpm: true` reports
  "TPM device not usable" and its `systemd-pcrlock-*` units fail (state `degraded`).
- `qemu-guest-agent`, systemd-networkd (DHCP on every ethernet link, so a
  second NIC on a lab network configures itself) and
  systemd-resolved, US keyboard layout, `C.UTF-8`, UTC.
- A root file system that fills the VM's disk. Plain images have a sparse
  16 GB root; LUKS images are built minimal (encryption writes every byte, so a
  big encrypted partition would cost its full size on disk). At boot,
  systemd-repart grows the root partition into free space and
  `qemu-lab-growroot.service` grows the LUKS volume and ext4 to match. The qemu-lab
  server creates each overlay with the manifest's `disk_gb` (20 GB), so every
  VM starts with a 20 GB root. On disk an image takes only what is used: about
  0.5–0.8 GB for minimal, 2–3 GB for KDE.

The credentials are deliberately fixed and public: these are disposable test
machines. Never put them on a network you don't control.

Each image comes with a JSON manifest (`pool/<name>.json`) that the qemu-lab
server reads: distro, role, firmware, whether it is encrypted and the
passphrase, the credentials, keyboard layout and default RAM/CPUs.

## Building

From an installed package (no checkout needed): `qemu-lab images build <debian|arch> <minimal|kde>
[--luks]` or `--all`, `qemu-lab images list`. It uses `mkosi` (>= 27) from `$MKOSI` or `PATH`, else
fetches v27.1 with git into `~/.local/share/mcp-qemu-lab/mkosi`, copies the bundled recipes to
`~/.local/share/mcp-qemu-lab/images` (the mkosi cache stays there between builds) and writes to the
configured pool (default `~/.local/share/mcp-qemu-lab/pool`). `qemu-lab doctor` checks the
prerequisites. In a source checkout it builds in place, like `images/build.sh` below.

Requirements on the host (Arch Linux here): `qemu-img`, `bubblewrap`, user
namespaces with an entry in `/etc/subuid` and `/etc/subgid`, network access.
No root and no distribution tools are needed on the host: mkosi builds its own
tools tree (`ToolsTree=default`) containing apt, pacman, systemd-repart and so on.

mkosi is pinned as a checkout in `.tools/mkosi` (v27.1):

```sh
git clone https://github.com/systemd/mkosi .tools/mkosi
git -C .tools/mkosi checkout v27.1
```

Build one image or the whole matrix:

```sh
images/build.sh debian minimal          # -> pool/debian-minimal.qcow2
images/build.sh arch kde
images/build.sh debian minimal luks
images/build.sh all                      # every entry in the MATRIX in build.sh
```

What `build.sh` does:

1. Runs mkosi with the distribution and the profiles for the role (`kde`) and
   disk (`luks`).
2. Converts the raw disk to qcow2 as `pool/<name>@<YYYYMMDD-HHMM>.qcow2`,
   read-only, and writes the manifest next to it.
3. Switches the symlinks `pool/<name>.qcow2` and `pool/<name>.json` to the new
   version with an atomic rename.

Running VMs use the versioned file they were started from (the server resolves
the symlink when it creates the overlay), so rebuilding never affects them.
Builds take a lock (`images/.build.lock`), so two builds started at once run
one after the other instead of corrupting mkosi's shared cache.
Old versions are removed with `qemu-lab pool gc`, which keeps every version a VM
still uses.

Build times on this host: about 4–5 minutes for a minimal image once the
tools tree and package caches exist; the first build also creates the tools
tree. KDE images take longer.

Rebuild regularly (for example from a nightly systemd timer or cron job) to
pick up distribution updates; that replaces updating machines in place.

## Checking an image without the server

`images/smoke-test.py` boots an image in a throwaway overlay with plain QEMU
and drives it over the serial console:

```sh
images/smoke-test.py debian-minimal --reboot --screenshot /tmp/shot.png
```

It unlocks LUKS when the manifest says so, logs in as `tester`, checks the OS
and `systemctl is-system-running`, lists failed units, and with `--reboot`
writes a file, reboots and checks the file is still there. Exit code 0 means
everything passed. If it fails, the work directory (serial log, QEMU log) is
kept and printed.

## Layout of `images/`

```
images/
├── mkosi.conf                 # shared: disk format, boot loader, kernel command line, locale
├── mkosi.conf.d/
│   ├── 10-debian.conf         # Debian release and base packages
│   ├── 10-arch.conf           # Arch base packages
│   └── 20-disk-plain.conf     # plain root partition unless the luks profile is selected
├── mkosi.profiles/
│   ├── kde/                   # KDE Plasma + SDDM, per-distro package lists, kde.postinst.chroot
│   └── luks/                  # encrypted root partition + passphrase
├── repart/plain/, repart/luks/  # systemd-repart partition layouts (ESP 512 MB + 16 GB root)
├── mkosi.extra/               # files copied into every image: sudoers, tmpfiles, repart.d,
│                              #   qemu-lab-growroot, systemd presets (10-qemu-lab.preset)
├── mkosi.postinst.chroot      # creates the test user, writes the networkd config
├── mkosi.finalize             # resolv.conf -> systemd-resolved stub
├── luks-passphrase            # test passphrase, mode 0600
├── build.sh                   # build + convert + publish to pool/
└── smoke-test.py              # standalone boot test
```

## Adding a role or a distribution

- **New role** (for example `gnome` or `hardened`): create
  `mkosi.profiles/<role>/mkosi.conf` with the shared settings and
  `mkosi.profiles/<role>/mkosi.conf.d/{debian,arch}.conf` with
  `[Match] Distribution=...` and the package names for each distribution. Add
  the role to the `case` and `MATRIX` in `build.sh`. A role can reduce rather
  than add, for example `RemovePackages=` or a smaller package list for a
  locked-down machine.
- **New distribution** supported by mkosi (Fedora, Ubuntu, openSUSE, ...): add
  `mkosi.conf.d/10-<distro>.conf` with its base packages, and package lists to
  each profile.
- **Windows** is out of scope for mkosi. A future Windows image would be built
  separately (for example with an unattended installation) and only needs to
  provide `pool/<name>.qcow2` plus a manifest for the server to use it.

## Boot chain

The standard images use systemd-boot, a UKI and mkosi's systemd-based initrd on both
distributions. The encrypted root is found by `systemd-gpt-auto-generator` through its
GPT partition type, so no `/etc/crypttab` is needed. This exercises the modern systemd
boot path, but the initrd is built once by mkosi: a package's initramfs hook
(mkinitcpio, initramfs-tools) never reaches the boot, and mkinitcpio's pacman hook finds
no `/boot/vmlinuz-linux`.

The **`-native` images** boot the distribution's own kernel and initrd, which the guest
regenerates with its own tools, so initramfs hooks and boot integration can be tested end
to end (the `native` mkosi profile, `mkosi.profiles/native/`):

- **Arch (`arch-minimal-native`)**: the ESP is mounted at `/boot` and holds
  `vmlinuz-linux`, `initramfs-linux.img` and a systemd-boot entry. `mkinitcpio` uses the
  systemd-based hooks (`base systemd autodetect … sd-encrypt filesystems fsck`); pacman's
  mkinitcpio hook, `mkinitcpio -P` and any hook a package adds to `/etc/mkinitcpio.conf`
  take effect at the next boot. The LUKS variant unlocks in the initrd via `sd-encrypt`
  (root found by its GPT type).
- **Debian (`debian-minimal-native`)**: `/boot` holds the kernel and the initramfs-tools
  initrd as usual; the ESP is mounted at `/efi`. Debian's own systemd-boot integration
  (`kernel-install`, entry token `debian`) copies kernel and initrd to the ESP after every
  kernel install and every `update-initramfs`. The kernel command line is in
  `/etc/kernel/cmdline`. The LUKS variant uses `/etc/crypttab`
  (`root PARTLABEL=root-x86-64 none luks,discard`) and `cryptsetup-initramfs`.

Tested: an initramfs hook added in the guest (initramfs-tools `init-top` script, mkinitcpio
install hook), the initrd regenerated with the distribution's command, reboot, and the
hook's effect is present after boot; `pacman -S mkinitcpio` regenerates the initrd without
errors.

GRUB is not covered yet; a profile with `Bootloader=grub` would follow the same pattern.

## Secure Boot

The standard (UKI) images are signed for UEFI Secure Boot: mkosi signs systemd-boot, the
kernel and the UKI with an image signing key that is created on the first build
(`images/mkosi.key`, `images/mkosi.crt`; for pip installs in
`~/.local/share/mcp-qemu-lab/images/`). The key never leaves the host and is not in git;
keep it, so that new builds are signed with the same key. Each manifest carries
`secure_boot_signed` and the certificate (`secure_boot_cert_pem`); a VM created with
`secure_boot: microsoft` gets Microsoft's keys plus this certificate enrolled and boots with
Secure Boot enforcing. systemd-boot's automatic key enrollment is off, so `setup-mode` VMs stay
in Setup Mode for tests that enroll their own keys.

The `-native` images boot the distribution's own, unsigned kernel and initrd and are not
signed (`secure_boot_signed: false`); use `setup-mode` or `off` with them.

## Enabling services

mkosi runs `systemctl preset-all` *after* the postinstall scripts, so
`systemctl enable` in a script is silently undone. Enable units with a preset
file instead: `mkosi.extra/usr/lib/systemd/system-preset/10-qemu-lab.preset` for
every image, `mkosi.profiles/<role>/mkosi.extra/usr/lib/systemd/system-preset/`
for a role (the KDE profile enables `sddm.service` this way).

## Console details that matter for tests

- The kernel command line is `console=tty0 console=ttyS0,115200n8`. The last
  `console=` becomes `/dev/console`, so the initrd's password prompt is shown
  on the serial console first. If a test needs the prompt on the screen
  instead, swap the order in a profile.
- The LUKS profile sets `systemd.default_device_timeout_sec=infinity` (also
  with the `rd.` prefix). Without it, the initrd gives up on the root device
  after 90 seconds without a passphrase and drops to emergency mode, which is
  too short for an agent that takes screenshots and thinks between steps.
- KDE images: the SDDM greeter can stay black for a minute or more after
  `login:` appears on serial (Debian's greeter renders in software on X11, slow
  when the host is busy), and then starts in an idle view showing a big clock.
  Take screenshots until it appears, click once to wake it, then type the
  password: the only user's password field has focus. `tests/acceptance.py`
  does exactly this, with retries.
- The serial getty probes the terminal with escape sequences right after it
  starts. Send the user name after the `login:` prompt has been quiet for a
  moment, or simply send it again if no `Password:` prompt follows.
