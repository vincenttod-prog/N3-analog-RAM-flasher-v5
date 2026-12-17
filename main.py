import os
import sys
import time
import threading
import subprocess
import customtkinter as ctk
import usb.core
import usb.util
import usb.backend.libusb1

def get_resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.abspath("."))
    return os.path.join(base_path, relative_path)

BIN_DIR = get_resource_path("bin")
PAYLOAD_ARM64 = get_resource_path(os.path.join("payload", "arm64"))
PAYLOAD_ROOT = get_resource_path(os.path.join("payload", "root_scripts"))

ADB_EXE = os.path.join(BIN_DIR, "adb.exe")
LIBUSB_DLL = os.path.join(BIN_DIR, "libusb-1.0.dll")
WDI_EXE = os.path.join(BIN_DIR, "wdi-simple.exe")

DJI_VID = 0x2CA3
TARGET_BOARD = "e3t_zv300"
TARGET_FW = "01.00.0900"
REMOTE_TMP_DIR = "/data/local/tmp/odji"

class N3FlasherBackend:
    def __init__(self, log_callback, status_callback):
        self.log = log_callback
        self.set_status = status_callback
        self.is_running = False
        self.watchdog_active = False

    def _run_cmd(self, cmd_list, timeout=15):
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        try:
            res = subprocess.run(
                cmd_list,
                capture_output=True,
                text=True,
                timeout=timeout,
                startupinfo=startupinfo
            )
            return res.returncode, res.stdout.strip(), res.stderr.strip()
        except Exception as e:
            return -1, "", str(e)

    def adb(self, *args, timeout=15):
        return self._run_cmd([ADB_EXE, *args], timeout=timeout)

    def check_and_install_winusb(self):
        self.log("[USB] Suche nach DJI Goggles N3 (VID 0x2CA3)...")
        backend = usb.backend.libusb1.get_backend(find_library=lambda x: LIBUSB_DLL)
        dev = usb.core.find(idVendor=DJI_VID, backend=backend)

        if dev is None:
            self.log("[USB] Kein DJI-Gerät über libusb sichtbar. Prüfe Windows-Treiber...")
            if os.path.exists(WDI_EXE):
                self.log("[TREIBER] Installiere WinUSB-Treiber für VID 0x2CA3 (bitte warten)...")
                rc, out, err = self._run_cmd(
                    [WDI_EXE, "--vid", "0x2CA3", "--type", "0", "--name", "DJI Goggles N3 (WinUSB)"],
                    timeout=45
                )
                if rc == 0:
                    self.log("[TREIBER] WinUSB erfolgreich eingerichtet.")
                    time.sleep(2)
                else:
                    self.log(f"[WARNUNG] WinUSB-Installer Rückgabe ({rc}): {err or out}")
            else:
                self.log("[WARNUNG] wdi-simple.exe nicht gefunden – überspringe Auto-Treiber.")

        dev = usb.core.find(idVendor=DJI_VID, backend=backend)
        if dev is not None:
            self.log(f"[USB] DJI-Schnittstelle erkannt (PID: {hex(dev.idProduct)}).")
            return True
        self.log("[FEHLER] DJI Goggles N3 nicht erkannt! Bitte USB-C-Kabel prüfen & Brille einschalten.")
        return False

    def trigger_temp_root(self):
        self.log("[ROOT] Prüfe bestehende ADB-Verbindung...")
        self.adb("start-server")
        rc, out, _ = self.adb("devices")
        if "\tdevice" not in out:
            self.log("[ROOT] ADB noch nicht aktiv. Starte OpenDJI / DUML Temp-Root...")
            root_triggered = False
            if os.path.exists(PAYLOAD_ROOT):
                for fname in os.listdir(PAYLOAD_ROOT):
                    if "root" in fname.lower() and fname.endswith(".py"):
                        script_path = os.path.join(PAYLOAD_ROOT, fname)
                        self.log(f"[ROOT] Führe Exploit-Skript aus: {fname}")
                        rc_r, out_r, err_r = self._run_cmd([sys.executable, script_path], timeout=25)
                        self.log(f"[ROOT] Output: {out_r or err_r}")
                        root_triggered = True
                        break
            if not root_triggered:
                self.log("[INFO] Kein externes Python-Root-Skript nötig oder bereits im DUML-Modus.")
            time.sleep(3)

        self.adb("root")
        time.sleep(1)
        rc, uid_out, err = self.adb("shell", "id")
        if "uid=0(root)" in uid_out:
            self.log("[ROOT] Erfolg! Temporärer Root-Zugriff aktiv (uid=0).")
            return True
        self.log(f"[FEHLER] Root-Prüfung fehlgeschlagen: {uid_out} {err}")
        return False

    def verify_n3_identity(self):
        self.log("[CHECK] Prüfe Hardware-Board und Firmware-Version...")
        _, board, _ = self.adb("shell", "getprop ro.product.board")
        _, hw, _ = self.adb("shell", "getprop ro.hardware")
        _, fw, _ = self.adb("shell", "getprop ro.build.display.id")
        _, dji_ver, _ = self.adb("shell", "getprop dji.build.version")

        detected_board = board or hw
        detected_fw = dji_ver or fw
        self.log(f"[CHECK] Erkanntes Board: '{detected_board}' | Firmware: '{detected_fw}'")

        if TARGET_BOARD not in detected_board:
            self.log(f"[ABBRUCH] Falsches Gerät! Erwartet '{TARGET_BOARD}', gefunden '{detected_board}'.")
            return False

        if TARGET_FW not in detected_fw:
            self.log(f"[ABBRUCH] Falsche Firmware! Benötigt '{TARGET_FW}', gefunden '{detected_fw}'.")
            return False

        self.log("[CHECK] Identität bestätigt: DJI Goggles N3 (e3t_zv300) auf FW 01.00.0900.")
        return True

    def deploy_and_start_ram_only(self):
        self.log("[ANALOG] Bereite flüchtiges RAM-Verzeichnis (/data/local/tmp/odji) vor...")
        self.adb("shell", f"rm -rf {REMOTE_TMP_DIR} && mkdir -p {REMOTE_TMP_DIR}")

        if not os.path.exists(PAYLOAD_ARM64) or not os.listdir(PAYLOAD_ARM64):
            self.log("[FEHLER] Keine kompilierten ARM64-Dateien im Payload gefunden!")
            return False

        files = os.listdir(PAYLOAD_ARM64)
        for f in files:
            local_f = os.path.join(PAYLOAD_ARM64, f)
            if os.path.isfile(local_f):
                self.log(f"[PUSH] Übertrage {f} in den RAM...")
                rc, _, err = self.adb("push", local_f, f"{REMOTE_TMP_DIR}/{f}")
                if rc != 0:
                    self.log(f"[FEHLER] Fehler beim Push von {f}: {err}")
                    return False

        self.adb("shell", f"chmod -R 755 {REMOTE_TMP_DIR}")

        self.log("[START] Starte Sparrow2 SDR-Daemon & injiziere Analog-UI (RAM-Only)...")
        start_cmd = (
            f"cd {REMOTE_TMP_DIR} && "
            f"nohup ./s2_sdr_daemon >/dev/null 2>&1 & "
            f"sleep 1 && "
            f"setprop wrap.dji_glasses 'LD_PRELOAD={REMOTE_TMP_DIR}/libodji_loader.so' && "
            f"killall dji_glasses"
        )
        self.adb("shell", start_cmd)
        time.sleep(3)

        _, sdr_pid, _ = self.adb("shell", "pidof s2_sdr_daemon")
        _, ui_pid, _ = self.adb("shell", "pidof dji_glasses")

        if sdr_pid and ui_pid:
            self.log(f"[ERFOLG] Analog-Mod läuft! (SDR PID: {sdr_pid} | UI PID: {ui_pid})")
            self.log("[HINWEIS] In der Brille: 5D-Stick drücken -> Status -> Switch Aircraft -> Analog FPV.")
            self.is_running = True
            self.start_watchdog()
            return True
        else:
            self.log("[WARNUNG] Prozess-Check unvollständig – stelle O4 sicherheitshalber wieder her...")
            self.stop_and_restore_o4()
            return False

    def start_watchdog(self):
        self.watchdog_active = True

        def _watch():
            while self.watchdog_active and self.is_running:
                time.sleep(4)
                _, ui_pid, _ = self.adb("shell", "pidof dji_glasses")
                _, sdr_pid, _ = self.adb("shell", "pidof s2_sdr_daemon")
                if not ui_pid:
                    self.log("[WATCHDOG] UI-Absturz erkannt! Stelle DJI O4 automatisch wieder her...")
                    self.stop_and_restore_o4()
                    break
                if sdr_pid:
                    self.set_status("ANALOG AKTIV (5.8 GHz RX)", "#2ecc71")

        threading.Thread(target=_watch, daemon=True).start()

    def stop_and_restore_o4(self):
        self.watchdog_active = False
        self.is_running = False
        self.set_status("STELLE DJI O4 WIEDER HER...", "#f39c12")
        self.log("[STOP] Deaktiviere Analog-Mod & bereinige RAM...")

        restore_cmd = (
            f"touch {REMOTE_TMP_DIR}/DISABLED ; "
            f"killall -9 s2_sdr_daemon 2>/dev/null ; "
            f"setprop wrap.dji_glasses '' ; "
            f"rm -rf {REMOTE_TMP_DIR} ; "
            f"killall dji_glasses"
        )
        self.adb("shell", restore_cmd)
        time.sleep(2)
        self.set_status("DJI O4 WIEDERHERGESTELLT (WERKSZUSTAND)", "#3498db")
        self.log("[STOP] DJI O4 Digital-System ist wieder aktiv. Keine dauerhaften Änderungen verblieben.")

class N3AnalogStudioApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("N3 Analog Studio — DJI Goggles N3 (e3t_zv300) RAM-Only Flasher")
        self.geometry("760x540")
        self.resizable(False, False)

        self.backend = N3FlasherBackend(self.append_log, self.update_status_badge)
        self._build_ui()

    def _build_ui(self):
        header = ctk.CTkFrame(self, corner_radius=10)
        header.pack(fill="x", padx=20, pady=(20, 10))

        title_lbl = ctk.CTkLabel(
            header,
            text="N3 ANALOG STUDIO",
            font=ctk.CTkFont(size=22, weight="bold")
        )
        title_lbl.pack(side="left", padx=15, pady=12)

        self.status_badge = ctk.CTkLabel(
            header,
            text="BEREIT (N3 VERBINDEN)",
            fg_color="#34495e",
            corner_radius=6,
            padx=12,
            pady=6,
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.status_badge.pack(side="right", padx=15, pady=12)

        info_frame = ctk.CTkFrame(self, corner_radius=10)
        info_frame.pack(fill="x", padx=20, pady=5)
        ctk.CTkLabel(
            info_frame,
            text="Ziel-Hardware: DJI Goggles N3 (e3t_zv300)  |  Erforderliche FW: 01.00.0900  |  Modus: 100% RAM-Only (Kein Flash-Write)",
            font=ctk.CTkFont(size=12),
            text_color="#bdc3c7"
        ).pack(pady=8)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20, pady=10)

        self.btn_start = ctk.CTkButton(
            btn_frame,
            text="▶  ANALOG-MOD STARTEN (RAM-ONLY)",
            height=48,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#27ae60",
            hover_color="#219150",
            command=self.on_start_clicked
        )
        self.btn_start.pack(side="left", expand=True, fill="x", padx=(0, 8))

        self.btn_stop = ctk.CTkButton(
            btn_frame,
            text="■  STOP / DJI O4 WIEDERHERSTELLEN",
            height=48,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#c0392b",
            hover_color="#962d22",
            command=self.on_stop_clicked
        )
        self.btn_stop.pack(side="right", expand=True, fill="x", padx=(8, 0))

        self.log_box = ctk.CTkTextbox(
            self,
            height=300,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#141414",
            text_color="#ecf0f1"
        )
        self.log_box.pack(fill="both", expand=True, padx=20, pady=(5, 20))
        self.append_log("System bereit. Bitte DJI Goggles N3 einschalten und per USB-C verbinden.")

    def append_log(self, msg: str):
        timestamp = time.strftime("%H:%M:%S")
        self.after(0, lambda: self._insert_text(f"[{timestamp}] {msg}\n"))

    def _insert_text(self, line: str):
        self.log_box.insert("end", line)
        self.log_box.see("end")

    def update_status_badge(self, text: str, color: str):
        self.after(0, lambda: self.status_badge.configure(text=text, fg_color=color))

    def on_start_clicked(self):
        self.btn_start.configure(state="disabled")
        threading.Thread(target=self._run_full_sequence, daemon=True).start()

    def _run_full_sequence(self):
        try:
            self.update_status_badge("PRÜFE USB & TREIBER...", "#e67e22")
            if not self.backend.check_and_install_winusb():
                self.update_status_badge("USB FEHLER", "#c0392b")
                return

            self.update_status_badge("STARTE TEMP-ROOT...", "#e67e22")
            if not self.backend.trigger_temp_root():
                self.update_status_badge("ROOT FEHLGESCHLAGEN", "#c0392b")
                return

            self.update_status_badge("PRÜFE N3 IDENTITÄT...", "#e67e22")
            if not self.backend.verify_n3_identity():
                self.update_status_badge("INKOMPATIBLE HARDWARE/FW", "#c0392b")
                return

            self.update_status_badge("LADE ANALOG-MOD IN RAM...", "#8e44ad")
            if self.backend.deploy_and_start_ram_only():
                self.update_status_badge("ANALOG AKTIV (5.8 GHz RX)", "#2ecc71")
            else:
                self.update_status_badge("START FEHLGESCHLAGEN", "#c0392b")
        finally:
            self.after(0, lambda: self.btn_start.configure(state="normal"))

    def on_stop_clicked(self):
        threading.Thread(target=self.backend.stop_and_restore_o4, daemon=True).start()

if __name__ == "__main__":
    app = N3AnalogStudioApp()
    app.mainloop()
