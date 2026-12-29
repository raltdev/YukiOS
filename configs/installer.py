import os
import re
import json
import errno
import getpass
import sys    
import subprocess
import tempfile
import grp
import pwd

# Official Arch repos only: the base system must not depend on the live ISO's third-party repos
ARCH_CONF = """[options]
Architecture = auto
SigLevel = Required DatabaseOptional
ParallelDownloads = 5
""" + "".join(f"[{repo}]\nInclude = /etc/pacman.d/mirrorlist\n" for repo in ("core", "extra", "multilib"))

MIN_DISK_BYTES = 20 * 1024**3
SECURE_BOOT_VAR = "/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"


class Installer:
    def __init__(self, user: str = None, password: str = None):
        self.user = (user or input("Enter your username: ")).strip()
        self.password = password or self.ask_password()
        self.working_dir = os.path.dirname(os.path.abspath(__file__))
        self.mirrors_dir = os.path.join(self.working_dir, "mirrors"); sys.path.append(self.mirrors_dir)
        self.binaries_dir = os.path.join(self.working_dir, "..", "binaries", "built", "apps")
        self.failed = []
        print(f"Working directory: {self.working_dir}") 
        
    def ask_password(self):
        while True:
            password = getpass.getpass("Enter your password: ")
            if password and password == getpass.getpass("Repeat your password: "):
                return password
            print("Passwords are empty or do not match, try again.")
        
    def run_command(self, command, shell=False, **kwargs):
        subprocess.run(command, shell=shell, check=True, **kwargs)
            
    def optional(self, name, step):
        """Run a non-essential step: on failure, restore the target's pacman.conf and carry on."""
        conf = "/mnt/etc/pacman.conf"
        with open(conf) as f:
            backup = f.read()
        try:
            step()
            self.run_command(["arch-chroot", "/mnt", "pacman", "-Sy"])
        except (Exception, SystemExit) as e:  # the mirror scripts call sys.exit()
            print(f"\033[1;31m[!] ERROR: {name} failed: {e}\033[0m", file=sys.stderr)
            self.failed.append(name)
            with open(conf, "w") as f:
                f.write(backup)
            
    def check_user(self):
        # IDs below 1000 are system accounts/groups that already exist on the target
        taken = False
        for lookup, field in ((pwd.getpwnam, "pw_uid"), (grp.getgrnam, "gr_gid")):
            try:
                number = getattr(lookup(self.user), field)
                taken = taken or number < 1000 or number == 65534
            except KeyError:
                pass
        if taken or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", self.user):
            sys.exit(f"Invalid or reserved username: {self.user!r}. Nothing was changed.")
        if not self.password or "\n" in self.password:
            sys.exit("The password cannot be empty. Nothing was changed.")
            
    def disk_problem(self, disk):
        """Why this disk cannot be used, or None."""
        info = subprocess.run(["lsblk", "-J", "-b", "-o", "PATH,TYPE,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINTS", disk], capture_output=True, text=True)
        devices = json.loads(info.stdout)["blockdevices"] if info.returncode == 0 else []
        if not devices or devices[0]["type"] != "disk":
            return "is not an existing disk"
        tree = list(devices)
        for device in tree:  # grows while iterating: walks every partition and holder
            tree.extend(device.get("children", []))
        # The live medium is not mounted with copytoram, so also recognise it by its contents
        try:
            with open("/proc/cmdline") as f:
                boot_ids = {word.split("=", 1)[1] for word in f.read().split() if word.startswith("archiso") and "=" in word}
        except OSError:
            boot_ids = set()
        if any(d["fstype"] == "iso9660" or d["label"] == "Ventoy" or {d["label"], d["uuid"]} & boot_ids for d in tree):
            return "is a live/installation medium"
        if any(any(d["mountpoints"]) for d in tree):
            return "is in use (mounted partition or swap), unmount it first"
        if any(d["type"] not in ("disk", "part") for d in tree):
            return "has active LUKS/LVM/RAID devices, close them first"
        if any(d["fstype"] == "zfs_member" for d in tree):
            return "belongs to a ZFS pool"
        # O_EXCL fails with EBUSY for users lsblk does not show (multi-device btrfs, ZFS...)
        for device in tree:
            try:
                os.close(os.open(device["path"], os.O_RDONLY | os.O_EXCL))
            except OSError as e:
                return "is in use by the kernel" if e.errno == errno.EBUSY else f"cannot be opened ({e})"
        if int(devices[0]["size"]) < MIN_DISK_BYTES:
            return f"is smaller than {MIN_DISK_BYTES // 1024**3} GiB"
        return None
        
    def choose_disk(self):
        print("Available disks and their contents:")
        self.run_command(["lsblk", "-e", "7,11", "-o", "NAME,TYPE,SIZE,FSTYPE,LABEL,MODEL"])
        while True:
            disk_input = input("\nEnter the disk to begin with the installation process (e.g., sda, nvme0n1): ").strip()
            # realpath turns /dev/disk/by-* aliases into the real device
            disk = os.path.realpath("/dev/" + disk_input.removeprefix("/dev/"))
            problem = self.disk_problem(disk)
            if not problem:
                return disk
            print(f"{disk} {problem}.")
            
    def choose_hardware(self):
        cpu, gpu = None, None
        
        while cpu not in ["1", "2"]:
            cpu = input("Enter your CPU brand:\n1) Intel\n2) AMD\n").strip()
        match cpu:
            case "1":
                cpu = "intel-ucode"
            case "2":
                cpu = "amd-ucode"
        
        while gpu not in ["1", "2", "3", "4"]:
            gpu = input("Enter your GPU brand:\n1) Intel\n2) AMD\n3) NVIDIA (GTX 16xx / RTX or newer)\n4) NVIDIA (older)\n").strip()
        match gpu:
            case "1":
                gpu = "mesa xf86-video-intel vulkan-intel"
            case "2":
                gpu = "mesa xf86-video-amdgpu vulkan-radeon"
            case "3":
                gpu = "nvidia-open-dkms nvidia-utils"
            case "4":
                gpu = "mesa vulkan-nouveau"
        
        return f"base linux linux-headers linux-firmware base-devel git curl wget networkmanager sudo vim nano openssh python grub efibootmgr {cpu} {gpu}".split()
            
    def secure_boot_enabled(self):
        try:
            with open(SECURE_BOOT_VAR, "rb") as f:
                return f.read()[-1:] == b"\x01"
        except OSError:
            return False
            
    def check_packages(self, tmp, packages):
        """Sync the Arch repos into a scratch database and resolve every selected package."""
        conf = os.path.join(tmp, "pacman.conf")
        with open(conf, "w") as f:
            f.write(ARCH_CONF)
        pacman = ["pacman", "--config", conf, "--dbpath", tmp]
        if subprocess.run(pacman + ["-Sy"]).returncode != 0:
            sys.exit("Cannot sync the package repositories (check your network). Nothing was changed.")
        if subprocess.run(pacman + ["-Sp", "--noconfirm"] + packages, stdout=subprocess.DEVNULL).returncode != 0:
            sys.exit("Some packages cannot be resolved (see above). Nothing was changed.")
        # An old live ISO has an old keyring, which would make pacstrap reject new signatures
        if subprocess.run(["pacman", "--config", conf, "-Sy", "--needed", "--noconfirm", "archlinux-keyring"]).returncode != 0:
            sys.exit("Cannot update archlinux-keyring. The disk was not touched.")
        return conf
            
    def disks(self, disk):
        if disk[-1].isdigit():
            part1 = disk + "p1"
            part2 = disk + "p2"
        else:
            part1 = disk + "1"
            part2 = disk + "2"
            
        # Formatting the disks
        self.run_command(["parted", "-s", disk, "mklabel", "gpt"])
        self.run_command(["parted", "-s", disk, "mkpart", "EFI", "fat32", "1MiB", "1G"])
        self.run_command(["parted", "-s", disk, "set", "1", "esp", "on"])
        self.run_command(["parted", "-s", disk, "mkpart", "primary", "ext4", "1G", "100%"])
        self.run_command(["mkfs.fat", "-F32", part1])
        self.run_command(["mkfs.ext4", "-F", part2])
        
        self.run_command(["mount", part2, "/mnt"])
        self.run_command(["mkdir", "-p", "/mnt/boot"])
        self.run_command(["mount", part1, "/mnt/boot"])
        
    def install_base(self, pacman_conf, packages):
        print(f"Installing base packages: {' '.join(packages)}")
        # The disk is already formatted: retry so a network hiccup does not leave the PC without a system
        for attempt in range(1, 4):
            try:
                self.run_command(["pacstrap", "-C", pacman_conf, "-K", "/mnt"] + packages)
                break
            except subprocess.CalledProcessError:
                if attempt == 3 or input("pacstrap failed. Check your network and press Enter to retry (q to quit): ").strip() == "q":
                    raise
        self.run_command("genfstab -U /mnt >> /mnt/etc/fstab", shell=True)
        
    def try_command(self, command, **kwargs):
        try:
            self.run_command(command, **kwargs)
        except subprocess.CalledProcessError as e:
            print(f"\033[1;31m[!] WARNING: {e}\033[0m", file=sys.stderr)
            self.failed.append(" ".join(command) if isinstance(command, list) else command)
        
    def arch_chroot(self):
        # Bootloader first, so a later failure still leaves a bootable system.
        # --removable writes EFI/BOOT/BOOTX64.EFI, used by firmware that loses or ignores the NVRAM entry.
        grub = ["arch-chroot", "/mnt", "grub-install", "--target=x86_64-efi", "--efi-directory=/boot"]
        self.run_command(grub + ["--removable"])
        self.try_command(grub + ["--bootloader-id=GRUB"])
        self.run_command(["arch-chroot", "/mnt", "grub-mkconfig", "-o", "/boot/grub/grub.cfg"])
        
        # Creating user and setting passwords (through stdin, never through a shell)
        self.run_command(["arch-chroot", "/mnt", "useradd", "-m", "-G", "wheel", self.user])
        self.run_command(["arch-chroot", "/mnt", "chpasswd"], input=f"root:{self.password}\n{self.user}:{self.password}\n", text=True)
        self.run_command(["arch-chroot", "/mnt", "sed", "-i", "s/^# %wheel ALL=(ALL:ALL) ALL/%wheel ALL=(ALL:ALL) ALL/", "/etc/sudoers"])
        self.run_command(["arch-chroot", "/mnt", "sed", "-i", "s/^# %wheel ALL=(ALL) ALL/%wheel ALL=(ALL) ALL/", "/etc/sudoers"])

        # Enable services
        self.run_command(["arch-chroot", "/mnt", "systemctl", "enable", "NetworkManager"])
        self.run_command(["arch-chroot", "/mnt", "systemctl", "enable", "sshd"])
        
        # Setting timezone and hardware clock
        self.try_command(["arch-chroot", "/mnt", "ln", "-sf", "/usr/share/zoneinfo/America/Santiago", "/etc/localtime"])
        self.try_command(["arch-chroot", "/mnt", "hwclock", "--systohc"])
        
        # Setting up locales and hostname
        self.try_command(["arch-chroot", "/mnt", "sed", "-i", "s/#en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/", "/etc/locale.gen"])
        self.try_command(["arch-chroot", "/mnt", "locale-gen"])
        self.try_command("echo LANG=en_US.UTF-8 > /mnt/etc/locale.conf", shell=True)
        self.try_command("echo KEYMAP=us > /mnt/etc/vconsole.conf", shell=True)
        self.try_command("echo YukiOS > /mnt/etc/hostname", shell=True)

    def enable_multilib(self):
        script = os.path.join("/mnt", "home", self.user, "pacman.py")
        self.run_command(["cp", os.path.join(self.working_dir, "pacman.py"), script])
        self.run_command(["arch-chroot", "/mnt", "python3", f"/home/{self.user}/pacman.py"])
        os.remove(script)
        self.run_command(["arch-chroot", "/mnt", "pacman", "-Syu", "--noconfirm"])

    def install_blackarch(self):
        import mirrors.blackarch.strap as blackarch
        blackarch.nalca_install(user = self.user)

    def install_cachyos(self):
        import mirrors.cachyos.mirrors as cachyos
        cachyos.nalca_install(user = self.user)
        self.run_command(["arch-chroot", "/mnt", "pacman", "-S", "--noconfirm", "linux-cachyos-lts", "linux-cachyos-lts-headers"])
        self.run_command(["arch-chroot", "/mnt", "grub-mkconfig", "-o", "/boot/grub/grub.cfg"])

    def install_binary(self, package):
        dest = f"/home/{self.user}/{package}"
        self.run_command(["cp", os.path.abspath(os.path.join(self.binaries_dir, package)), "/mnt" + dest])
        self.run_command(["arch-chroot", "/mnt", "pacman", "-U", "--noconfirm", dest])
        self.run_command(["arch-chroot", "/mnt", "rm", dest])

    def setup_secureboot(self):
        print("Setting up Secure Boot...")
        try:
            self.run_command(["arch-chroot", "/mnt", "pacman", "-S", "--noconfirm", "sbctl"])
            self.run_command(["arch-chroot", "/mnt", "sbctl", "create-keys"])
            
            try:
                self.run_command(["arch-chroot", "/mnt", "sbctl", "enroll-keys", "-m"])
            except Exception as e:
                print(f"Warning: Could not enroll keys (system might not be in Setup Mode): {e}")
                
            # Sign the bootloader
            try:
                self.run_command(["arch-chroot", "/mnt", "sbctl", "sign", "-s", "/boot/EFI/GRUB/grubx64.efi"])
            except Exception as e:
                print(f"Warning: Could not sign GRUB: {e}")
                
            # Sign the kernel
            try:
                self.run_command(["arch-chroot", "/mnt", "bash", "-c", "for kernel in /boot/vmlinuz-*; do sbctl sign -s \"$kernel\"; done"])
            except Exception as e:
                print(f"Warning: Could not sign kernel(s): {e}")
                
            # Verify status
            self.run_command(["arch-chroot", "/mnt", "sbctl", "status"])
            print("Secure Boot setup completed.")
            
        except Exception as e:
            print(f"\033[1;31m[!] ERROR: Failed to setup secure boot: {e}\033[0m", file=sys.stderr)


    def choose_desktop(self):
        kde_plasma = ["plasma", "sddm", "konsole", "dolphin"]
        gnome = ["gnome", "gdm"]
        xfce = ["xfce4", "xfce4-goodies", "lightdm", "lightdm-gtk-greeter"]
        cinnamon = ["cinnamon", "nemo", "lightdm", "lightdm-gtk-greeter"]
        mate = ["mate", "mate-extra", "lightdm", "lightdm-gtk-greeter"]
        lxqt = ["lxqt", "sddm"]
        lxde = ["lxde", "lxdm"]
        budgie = ["budgie-desktop", "lightdm", "lightdm-gtk-greeter"]
        deepin = ["deepin", "deepin-extra", "lightdm", "lightdm-gtk-greeter"]
        enlightenment = ["enlightenment", "terminology", "lightdm", "lightdm-gtk-greeter"]
        cosmic = ["cosmic-session", "cosmic-greeter"]

        hyprland = ["hyprland", "kitty", "waybar", "sddm", "wofi", "rofi", "swaybg"]
        sway = ["sway", "swaybg", "swaylock", "swayidle", "waybar", "sddm", "alacritty", "dmenu"]
        river = ["river", "foot", "waybar", "swaybg", "wofi"]
        wayfire = ["wayfire", "alacritty", "wofi", "waybar"]
        labwc = ["labwc", "foot", "waybar", "swaybg", "wofi"]
        niri = ["niri", "waybar", "alacritty", "fuzzel"]
        cage = ["cage", "alacritty"]

        i3 = ["i3-wm", "i3status", "i3lock", "dmenu", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        bspwm = ["bspwm", "sxhkd", "polybar", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        awesome = ["awesome", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        xmonad = ["xmonad", "xmonad-contrib", "xmobar", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        qtile = ["qtile", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        openbox = ["openbox", "tint2", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        icewm = ["icewm", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        fluxbox = ["fluxbox", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        herbstluftwm = ["herbstluftwm", "dmenu", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        jwm = ["jwm", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]
        stumpwm = ["stumpwm", "rofi", "alacritty", "lightdm", "lightdm-gtk-greeter"]

        desktops = {
            "1": ("KDE Plasma", kde_plasma, "sddm"),
            "2": ("GNOME", gnome, "gdm"),
            "3": ("XFCE", xfce, "lightdm"),
            "4": ("Cinnamon", cinnamon, "lightdm"),
            "5": ("MATE", mate, "lightdm"),
            "6": ("LXQt", lxqt, "sddm"),
            "7": ("LXDE", lxde, "lxdm"),
            "8": ("Budgie", budgie, "lightdm"),
            "9": ("Deepin", deepin, "lightdm"),
            "10": ("Hyprland", hyprland, "sddm"),
            "11": ("Sway", sway, "sddm"),
            "12": ("i3-wm", i3, "lightdm"),
            "13": ("bspwm", bspwm, "lightdm"),
            "14": ("Awesome", awesome, "lightdm"),
            "15": ("xmonad", xmonad, "lightdm"),
            "16": ("qtile", qtile, "lightdm"),
            "17": ("None (TTY only)", None, None)
        }

        def de_select():
            de = None
            options = list(desktops.keys())
            
            while de not in options:
                print("\nSelect your Desktop Environment or Window Manager:")
                for key, value in desktops.items():
                    print(f"{key}) {value[0]}")
                de = input(f"Selection (1-{len(options)}): ").strip()
            
            selected_de = desktops[de]
            if selected_de[1] is None:
                return [], None
            
            return selected_de[1], selected_de[2]

        return de_select()

    def install_desktop(self, packages, display_manager):
        self.run_command(["arch-chroot", "/mnt", "pacman", "-S", "--noconfirm"] + packages)
        if display_manager:
            self.run_command(["arch-chroot", "/mnt", "systemctl", "enable", display_manager])

    def verify_boot(self):
        for path in ("/mnt/boot/vmlinuz-linux", "/mnt/boot/initramfs-linux.img", "/mnt/boot/grub/grub.cfg", "/mnt/boot/EFI/BOOT/BOOTX64.EFI"):
            if not os.path.isfile(path) or not os.path.getsize(path):
                sys.exit(f"DO NOT REBOOT: {path} is missing, the installed system would not boot.")
        
    def run(self):
        # Preflight: everything that can fail or needs an answer happens before touching the disk
        if os.geteuid() != 0:
            sys.exit("Run the installer as root.")
        if not os.path.isdir("/sys/firmware/efi"):
            sys.exit("This installer needs UEFI boot mode. Nothing was changed.")
        if self.secure_boot_enabled():
            sys.exit("Secure Boot is enabled: disable it in the firmware setup first. Nothing was changed.")
        self.check_user()
        base_packages = self.choose_hardware()
        desktop_packages, display_manager = self.choose_desktop()
        disk = self.choose_disk()
        with tempfile.TemporaryDirectory(prefix="yukios-preflight-") as tmp:
            pacman_conf = self.check_packages(tmp, base_packages + desktop_packages)
            if input(f"\nALL DATA ON {disk} WILL BE LOST. Type ERASE {disk} to continue: ").strip() != f"ERASE {disk}":
                sys.exit("Cancelled. Nothing was changed.")

            problem = self.disk_problem(disk)  # it may have changed while the user was answering
            if problem:
                sys.exit(f"{disk} {problem}. The disk was not touched.")
            self.disks(disk)
            self.install_base(pacman_conf, base_packages)
        self.arch_chroot()

        if desktop_packages:
            self.optional("Desktop environment", lambda: self.install_desktop(desktop_packages, display_manager))
        self.optional("Multilib", self.enable_multilib)
        self.optional("BlackArch", self.install_blackarch)
        self.optional("CachyOS", self.install_cachyos)
        # yay comes from the CachyOS/BlackArch repos
        self.optional("yay", lambda: self.run_command(["arch-chroot", "/mnt", "pacman", "-S", "--noconfirm", "yay"]))
        self.optional("PortProton", lambda: self.install_binary("portproton.pkg.tar.zst"))

        self.verify_boot()
        if self.failed:
            print(f"\033[1;31m[!] Installed, but these optional steps failed: {', '.join(self.failed)}\033[0m")
        print("Installation complete! Reboot your system and remove the installation media.")
