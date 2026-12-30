#!/usr/bin/env python3
# strap.py - setup BlackArch Linux keyring and install initial packages

import os
import re
import sys
import tempfile
import urllib.request
import subprocess
import shutil
import glob

MIRROR_F = "blackarch-mirrorlist"
REPO = "https://blackarch.org/blackarch/blackarch/os/x86_64"
# keep in sync with KEYRING_SIGNERS in https://blackarch.org/strap.sh
KEYRING_SIGNERS = (
    "8F9A9793CB8591147C2EC70566E0CDBD1E01F333",
    "A0917C4147A37007CB54C1CFD295AA940EFDDF62",
    "4345771566D76038C7FEB43863EC0ADBEA87E4E3",
    "F9A6E68A711354D84A9B91637533BAFE69A25079",
)

def err(msg):
    print(f"\033[1;31m[-] ERROR: {msg}\033[0m", file=sys.stderr)
    sys.exit(1337)

def warn(msg):
    print(f"\033[1;31m[!] WARNING: {msg}\033[0m", file=sys.stderr)

def msg_print(msg):
    print(f"\033[1;32m[+] {msg}\033[0m")

def check_priv():
    if os.geteuid() != 0:
        err("you must be root")

def check_internet():
    try:
        urllib.request.urlopen('https://blackarch.org/', timeout=8)
    except Exception:
        err("You don't have an Internet connection!")

def fetch_keyring():
    try:
        urllib.request.urlretrieve(f"{REPO}/blackarch.db", "blackarch.db")
        desc = subprocess.check_output(['bsdtar', '-xOf', 'blackarch.db', 'blackarch-keyring-*/desc'], text=True).splitlines()
        package = os.path.basename(desc[desc.index('%FILENAME%') + 1])
        if not re.fullmatch(r'blackarch-keyring-[0-9][\w.+-]*-any\.pkg\.tar\.(zst|xz)', package):
            raise ValueError(f"unexpected package name: {package!r}")
        urllib.request.urlretrieve(f"{REPO}/{package}", package)
        urllib.request.urlretrieve(f"{REPO}/{package}.sig", f"{package}.sig")
    except Exception as e:
        err(f"Failed to fetch keyring: {e}")
    return package

def verify_keyring(package):
    # throwaway keyring so root's ~/.gnupg is left alone
    with tempfile.TemporaryDirectory() as home:
        gpg = ['gpg', '--homedir', home]
        for fingerprint in KEYRING_SIGNERS:
            for server in ("keyserver.ubuntu.com", "hkps://keyserver.ubuntu.com:443", "hkps://pgp.mit.edu"):
                if subprocess.run(gpg + ['--keyserver', server, '--recv-keys', fingerprint],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    break
        result = subprocess.run(gpg + ['--status-fd', '1', '--verify', f"{package}.sig", package],
                                capture_output=True, text=True)
        subprocess.run(['gpgconf', '--homedir', home, '--kill', 'all'], check=False)
    # last field of VALIDSIG is the primary key fingerprint (handles subkeys)
    signers = [line.split()[-1] for line in result.stdout.splitlines() if line.startswith('[GNUPG:] VALIDSIG ')]
    if result.returncode != 0 or not signers or any(signer not in KEYRING_SIGNERS for signer in signers):
        err("invalid or untrusted keyring signature. please stop by https://matrix.to/#/#BlackArch:matrix.org")
    msg_print(f"Keyring signed by {signers[0]}")

def check_pacman_gnupg():
    subprocess.run(['pacman-key', '--init'], check=True)

def install_keyring(package):
    os.mkdir('pkg')
    subprocess.run(['bsdtar', '-xf', package, '-C', 'pkg', 'usr/share/pacman/keyrings'], check=True)
    os.makedirs('/usr/share/pacman/keyrings', exist_ok=True)
    for path in glob.glob('pkg/usr/share/pacman/keyrings/*'):
        shutil.copy(path, '/usr/share/pacman/keyrings/')
    subprocess.run(['pacman-key', '--populate', 'blackarch'], check=True)
    subprocess.run(['pacman', '-U', '--noconfirm', '--overwrite', '/usr/share/pacman/keyrings/blackarch*', package], check=True)

def get_mirror():
    mirror_p = "/etc/pacman.d"
    mirror_r = "https://blackarch.org"
    msg_print("fetching new mirror list...")
    try:
        urllib.request.urlretrieve(f"{mirror_r}/{MIRROR_F}", f"{mirror_p}/{MIRROR_F}")
    except Exception:
        err(f"we couldn't fetch the mirror list from: {mirror_r}/{MIRROR_F}")
    msg_print(f"you can change the default mirror under {mirror_p}/{MIRROR_F}")

def update_pacman_conf():
    conf_path = "/etc/pacman.conf"
    
    if os.path.exists(conf_path):
        with open(conf_path, 'r') as f:
            lines = f.readlines()
        
        with open(conf_path, 'w') as f:
            skip_next = False
            for line in lines:
                if skip_next:
                    skip_next = False
                    continue
                if 'blackarch' in line:
                    skip_next = True
                    continue
                f.write(line)
        
        with open(conf_path, 'a') as f:
            f.write("\n[blackarch]\n")
            f.write(f"Include = /etc/pacman.d/{MIRROR_F}\n")

def pacman_update():
    subprocess.run(['pacman', '-Syy'], check=True)

def pacman_upgrade():
    subprocess.run(['pacman', '-Su', '--noconfirm'], check=True)

def blackarch_setup():
    msg_print('installing blackarch keyring...')
    check_priv()
    
    old_umask = os.umask(0o022)
    try:
        with tempfile.TemporaryDirectory(prefix="blackarch_strap.") as tmpdir:
            old_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                check_internet()
                package = fetch_keyring()
                verify_keyring(package)
                check_pacman_gnupg()
                install_keyring(package)
            finally:
                os.chdir(old_cwd)
                
        print()
        msg_print('keyring installed successfully')
        
        conf_path = "/etc/pacman.conf"
        has_blackarch = False
        if os.path.exists(conf_path):
            with open(conf_path, 'r') as f:
                if '[blackarch]' in f.read():
                    has_blackarch = True
                    
        if not has_blackarch:
            msg_print('configuring pacman')
            get_mirror()
            msg_print('updating pacman.conf')
            update_pacman_conf()
            
        msg_print('updating package databases')
        pacman_update()
        pacman_upgrade()
    finally:
        os.umask(old_umask)
        
    msg_print('installing blackarch-mirrorlist package')
    subprocess.run(['pacman', '-S', '--noconfirm', 'blackarch-mirrorlist'], check=True)
    
    pacnew_file = "/etc/pacman.d/blackarch-mirrorlist.pacnew"
    mirror_file = "/etc/pacman.d/blackarch-mirrorlist"
    if os.path.exists(pacnew_file):
        shutil.move(pacnew_file, mirror_file)
        
    msg_print('BlackArch repository is ready!')
    msg_print('You can install `blackarch-officials` metapackage with the most popular tools using the command below:')
    msg_print('sudo pacman -S --needed blackarch-officials')

def nalca_install(root="/mnt", user: str = ""):
    msg_print(f"Installing BlackArch mirrors into target {root} via arch-chroot...")
    script_path = os.path.abspath(__file__)
    dest_path = os.path.join(root, "home", user, "strap.py")
    os.makedirs(os.path.join(root, "home", user), exist_ok=True)
    shutil.copy2(script_path, dest_path)
    try:
        subprocess.run(["arch-chroot", root, "python3", f"/home/{user}/strap.py"], check=True)
    finally:
        os.remove(dest_path)
    msg_print("BlackArch setup completed successfully.")

if __name__ == '__main__':
    blackarch_setup()