<h1 align='center'>
TSeaL
</h1>

<p align='center'>
Bootloader unlock for TCL Flip 3 (T435S, T435X, T435WS)
</p>

<p align="center">
    <img src="https://img.shields.io/badge/built-BS%22D-brightgreen" />
</p>

---

### ⚠️ Disclaimer:
### As with all my tools, I take no responsibility for anything that happens to your device as a result of usage.
### Read through the instructions once first and understand what it entails before continuing!

## Requirements

- TCL Flip 3
- USB-C cable
- macOS/Linux (untested on Windows)
- ADB/fastboot

## Process  
### Please be meticulous in following the instructions. Limited support will be provided.  

> [!CAUTION]
> This process will factory reset your device! Ensure your files are backed up before continuing.  

#### Tip: Replace (Ctrl/Cmd + H) each occurrence of `<device-model>` in the commands below with your device's model number (e.g. `t435s`) to target the right firehose loader for easy copy paste.

0. Clone the repo, open your favorite terminal, navigate to this dir, and connect your phone to the computer.
1. Backup your stock bootloaders in case something goes wrong:
    a. `python3 edl.py --loader loaders/<device-model>.mbn read sbl1 BACKUP/sbl1.mbn`
    b. `python3 edl.py --loader loaders/<device-model>.mbn read aboot BACKUP/aboot.mbn`
2. Turn off your phone, hold both side volume buttons, and simultaneously hold the power button. Once the TCL logo appears, release all buttons, and when prompted, hold Vol Up until the phone enters EDL mode (blank screen).
3. Flash the patched bootloaders:
    a. `python3 edl.py --loader loaders/<device-model>.mbn write sbl1 images/sbl1_patched.mbn`
    b. `python3 edl.py --loader loaders/<device-model>.mbn write aboot images/aboot_patched.mbn`
4. While holding the power button, **simultaneously** run the exploit script. Device will boot into fastboot mode (w/ TSeaL™ logo visible):
    a. `python3 exploit.py --loader loaders/<device-model>.mbn`
5. Connect to fastboot and run commands:
    a. `fastboot oem unlock`
    b. `fastboot reboot`
6. Wipe userdata (will take a few minutes):
    a. `python3 edl.py --loader loaders/<device-model>.mbn erase userdata`
7. Restore stock bootloaders:
    a. `python3 edl.py --loader loaders/<device-model>.mbn write aboot images/aboot_stock.mbn`
    b. `python3 edl.py --loader loaders/<device-model>.mbn write sbl1 images/sbl1_stock.mbn`
8. Restart device:
    - `python3 edl.py --loader loaders/<device-model>.mbn reset`

#### Congratulations, your device will now boot with an unlocked bootloader!  
You can now flash custom `boot.img`, `system`, `vendor`, etc. Be sure to use a vbmeta without dm-verity enforcement for any of the latter.  


## Credits
- **[AlephSecurity](https://alephsecurity.com)** - Firehose discoveries and relevations
- **[SmokedFish](https://github.com/Smoked-Fish)** - Shellcode delivery technique
- Talented individuals in the BananaHackers community for their  knowledge and insights
- **[5E7EN](https://github.com/5E7EN)** - TSeaL™ - that's us!

If you integrate this tool elsewhere, please credit accordingly and keep the license in mind.
