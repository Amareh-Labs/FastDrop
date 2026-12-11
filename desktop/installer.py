"""FastDrop Windows Setup Wizard (bundles FastDrop.exe and installs with shortcuts & firewall rule)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import winreg
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont, QFontDatabase, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "FastDrop"
APP_VERSION = "1.0.0"


def payload_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent / "dist_payload"))
    return base / name


def create_shortcut(lnk_path: Path, target_exe: Path, icon_path: Path, desc: str) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps = (
        f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{str(lnk_path).replace(chr(39), chr(39)*2)}');"
        f"$s.TargetPath = '{str(target_exe).replace(chr(39), chr(39)*2)}';"
        f"$s.WorkingDirectory = '{str(target_exe.parent).replace(chr(39), chr(39)*2)}';"
        f"$s.IconLocation = '{str(icon_path).replace(chr(39), chr(39)*2)}';"
        f"$s.Description = '{desc}';"
        f"$s.Save()"
    )
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        startupinfo=si,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
    )


def add_firewall_rule(exe_path: Path) -> None:
    cmd_args = (
        f'advfirewall firewall delete rule name="FastDrop Local Transfer" & '
        f'netsh advfirewall firewall add rule name="FastDrop Local Transfer" '
        f'dir=in action=allow program="{exe_path}" enable=yes profile=any'
    )
    ps = (
        f"Start-Process -FilePath 'cmd.exe' -ArgumentList '/c netsh {cmd_args}' "
        f"-Verb RunAs -WindowStyle Hidden -Wait"
    )
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            startupinfo=si,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
    except Exception:
        pass


class InstallerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("نصب FastDrop — انتقال فایل آفلاین")
        self.setFixedSize(560, 450)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)

        ico = payload_path("icon.ico")
        if ico.exists():
            self.setWindowIcon(QIcon(str(ico)))

        vazir = "Tahoma"
        nazanin = "Tahoma"
        for fname, target in (("vazirmatn_regular.ttf", "v"), ("vazirmatn_bold.ttf", "v"), ("b_nazanin.ttf", "n")):
            fp = payload_path(os.path.join("fonts", fname))
            if not fp.exists():
                fp = Path(__file__).resolve().parent / "assets" / "fonts" / fname
            if fp.exists():
                fid = QFontDatabase.addApplicationFont(str(fp))
                fams = QFontDatabase.applicationFontFamilies(fid)
                if fams:
                    if target == "v":
                        vazir = fams[0]
                    else:
                        nazanin = fams[0]

        default_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Programs" / APP_NAME
        self.installed_exe: Path | None = None

        central = QWidget()
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        lay.setContentsMargins(24, 22, 24, 22)
        lay.setSpacing(14)

        banner = QFrame()
        banner.setObjectName("Banner")
        b_lay = QVBoxLayout(banner)
        b_lay.setContentsMargins(18, 16, 18, 16)
        b_lay.setSpacing(4)
        t = QLabel("نصب برنامه FastDrop (نسخه ویندوز)")
        t.setObjectName("Title")
        s = QLabel("انتقال مستقیم و سریع فایل بین گوشی، لپ‌تاپ و کامپیوتر روی وای‌فای یا هات‌اسپات بدون اینترنت")
        s.setObjectName("Sub")
        s.setWordWrap(True)
        b_lay.addWidget(t)
        b_lay.addWidget(s)
        lay.addWidget(banner)

        dir_lbl = QLabel("مسیر نصب:")
        dir_row = QHBoxLayout()
        self.dir_input = QLineEdit(str(default_dir))
        self.dir_input.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        browse_btn = QPushButton("تغییر مسیر")
        browse_btn.setObjectName("SecBtn")
        browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        browse_btn.clicked.connect(self._browse)
        dir_row.addWidget(self.dir_input, 1)
        dir_row.addWidget(browse_btn)

        lay.addWidget(dir_lbl)
        lay.addLayout(dir_row)

        self.chk_desktop = QCheckBox("ساخت میانبر روی دسکتاپ")
        self.chk_desktop.setChecked(True)
        self.chk_start = QCheckBox("افزودن به منوی استارت (Start Menu)")
        self.chk_start.setChecked(True)
        self.chk_context = QCheckBox("افزودن به منوی کلیک‌راست فایل‌ها و Send To ویندوز")
        self.chk_context.setChecked(True)
        self.chk_firewall = QCheckBox("اجازه دسترسی فایروال ویندوز برای شبکه محلی (توصیه شده)")
        self.chk_firewall.setChecked(True)

        lay.addWidget(self.chk_desktop)
        lay.addWidget(self.chk_start)
        lay.addWidget(self.chk_context)
        lay.addWidget(self.chk_firewall)

        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("Status")
        self.status_lbl.setWordWrap(True)
        lay.addWidget(self.status_lbl)
        lay.addStretch(1)

        btn_row = QHBoxLayout()
        self.install_btn = QPushButton("نصب FastDrop")
        self.install_btn.setObjectName("PriBtn")
        self.install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.install_btn.setMinimumHeight(44)
        self.install_btn.clicked.connect(self._install)

        self.launch_btn = QPushButton("اجرای FastDrop")
        self.launch_btn.setObjectName("LimeBtn")
        self.launch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.launch_btn.setMinimumHeight(44)
        self.launch_btn.setVisible(False)
        self.launch_btn.clicked.connect(self._launch)

        close_btn = QPushButton("بستن")
        close_btn.setObjectName("SecBtn")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setMinimumHeight(44)
        close_btn.clicked.connect(self.close)

        btn_row.addWidget(self.install_btn, 1)
        btn_row.addWidget(self.launch_btn, 1)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

        self.setFont(QFont(vazir, 10))
        self.setStyleSheet(
            f"""
            QMainWindow {{ background: #191919; }}
            QLabel, QCheckBox {{ color: #F3F4F6; font-family: '{vazir}', 'Tahoma'; }}
            #Banner {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #750E21, stop:0.55 #B9381F, stop:1 #E3651D);
                border-radius: 16px;
            }}
            #Title {{ font-size: 17px; font-weight: bold; color: #FFFFFF; }}
            #Sub {{ font-family: '{nazanin}', '{vazir}'; font-size: 14px; color: #FDE8D8; }}
            QLineEdit {{
                background: #211D1E; color: #FFFFFF; border: 1px solid #3A2529;
                border-radius: 10px; padding: 8px; font-size: 12px;
            }}
            #PriBtn {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #750E21, stop:0.5 #E3651D, stop:1 #F97316);
                color: #FFFFFF; border: 1px solid #F97316;
                border-radius: 12px; font-weight: bold; font-size: 13.5px; padding: 8px 18px;
            }}
            #PriBtn:hover {{ border-color: #BED754; }}
            #LimeBtn {{
                background: #BED754; color: #191919; border: none;
                border-radius: 12px; font-weight: bold; font-size: 13.5px; padding: 8px 18px;
            }}
            #SecBtn {{
                background: #750E21; color: #FFFFFF; border: 1px solid #991B32;
                border-radius: 12px; font-weight: bold; padding: 8px 14px;
            }}
            #SecBtn:hover {{ border-color: #E3651D; }}
            #Status {{ color: #BED754; font-size: 12.5px; font-weight: bold; }}
            """
        )

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "انتخاب پوشه نصب", self.dir_input.text())
        if chosen:
            self.dir_input.setText(str(Path(chosen) / APP_NAME))

    def _install(self) -> None:
        src_exe = payload_path("FastDrop.exe")
        src_ico = payload_path("icon.ico")
        if not src_exe.exists():
            QMessageBox.critical(self, "خطا", "فایل اجرایی برنامه در بسته نصب یافت نشد.")
            return

        target_dir = Path(self.dir_input.text().strip())
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            dst_exe = target_dir / "FastDrop.exe"
            dst_ico = target_dir / "icon.ico"
            shutil.copy2(src_exe, dst_exe)
            if src_ico.exists():
                shutil.copy2(src_ico, dst_ico)

            uninst_bat = target_dir / "uninstall.bat"
            uninst_bat.write_text(
                f'@echo off\r\n'
                f'taskkill /F /IM FastDrop.exe >nul 2>&1\r\n'
                f'del /Q "%USERPROFILE%\\Desktop\\FastDrop.lnk" >nul 2>&1\r\n'
                f'del /Q "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\FastDrop.lnk" >nul 2>&1\r\n'
                f'del /Q "%APPDATA%\\Microsoft\\Windows\\SendTo\\FastDrop.lnk" >nul 2>&1\r\n'
                f'reg delete "HKCU\\Software\\Classes\\*\\shell\\FastDropSend" /f >nul 2>&1\r\n'
                f'reg delete "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{APP_NAME}" /f >nul 2>&1\r\n'
                f'cd /d "%TEMP%"\r\n'
                f'rmdir /S /Q "{target_dir}"\r\n',
                encoding="utf-8",
            )

            if self.chk_desktop.isChecked():
                desktop = Path(os.environ["USERPROFILE"]) / "Desktop"
                create_shortcut(desktop / "FastDrop.lnk", dst_exe, dst_ico, "FastDrop - انتقال فایل آفلاین")

            if self.chk_start.isChecked():
                start_menu = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
                create_shortcut(start_menu / "FastDrop.lnk", dst_exe, dst_ico, "FastDrop - انتقال فایل آفلاین")

            if self.chk_context.isChecked():
                sendto = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "SendTo"
                create_shortcut(sendto / "FastDrop.lnk", dst_exe, dst_ico, "ارسال فایل با FastDrop")
                ctx_key = r"Software\Classes\*\shell\FastDropSend"
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, ctx_key) as ck:
                    winreg.SetValueEx(ck, "", 0, winreg.REG_SZ, "ارسال با FastDrop")
                    winreg.SetValueEx(ck, "Icon", 0, winreg.REG_SZ, str(dst_ico))
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, ctx_key + r"\command") as cmdk:
                    winreg.SetValueEx(cmdk, "", 0, winreg.REG_SZ, f'"{dst_exe}" "%1"')

            key_path = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "FastDrop")
                winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
                winreg.SetValueEx(k, "Publisher", 0, winreg.REG_SZ, "FastDrop")
                winreg.SetValueEx(k, "InstallLocation", 0, winreg.REG_SZ, str(target_dir))
                winreg.SetValueEx(k, "DisplayIcon", 0, winreg.REG_SZ, str(dst_ico))
                winreg.SetValueEx(k, "UninstallString", 0, winreg.REG_SZ, f'cmd /c "{uninst_bat}"')

            if self.chk_firewall.isChecked():
                self.status_lbl.setText("در حال تنظیم فایروال ویندوز...")
                QApplication.processEvents()
                add_firewall_rule(dst_exe)

            self.installed_exe = dst_exe
            self.status_lbl.setText("نصب FastDrop با موفقیت کامل شد! اکنون می‌توانید برنامه را اجرا کنید.")
            self.install_btn.setVisible(False)
            self.launch_btn.setVisible(True)
        except Exception as exc:
            QMessageBox.critical(self, "خطا در نصب", f"نصب با خطا مواجه شد:\n{exc}")

    def _launch(self) -> None:
        if self.installed_exe and self.installed_exe.exists():
            subprocess.Popen([str(self.installed_exe)], cwd=str(self.installed_exe.parent))
        self.close()


def main() -> None:
    app = QApplication(sys.argv)
    app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    w = InstallerWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
