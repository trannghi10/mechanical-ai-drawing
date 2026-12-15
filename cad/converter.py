from pathlib import Path
import subprocess
import os
import shutil
import logging
import threading
import uuid

LOG = logging.getLogger(__name__)


def hidden_subprocess_kwargs() -> dict:
    """Return Windows subprocess kwargs that suppress console windows."""
    if os.name != 'nt':
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0  # SW_HIDE
    return {
        'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000),
        'startupinfo': startupinfo,
    }


def run_oda_hidden(command: list, timeout: int = 180) -> subprocess.CompletedProcess:
    """Execute ODAFileConverter without showing any GUI window or stealing desktop focus.

    ODAFileConverter.exe is a Qt GUI executable on Windows, so CREATE_NO_WINDOW alone
    still allows Qt dialogs to flash on screen. Launching it on an isolated invisible
    Win32 Desktop (CreateDesktopW + CreateProcessW) guarantees zero visible popup.
    """
    cmd_strs = [str(c) for c in command]
    if os.name == 'nt':
        try:
            import ctypes
            import ctypes.wintypes as wt

            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            desk_name = f"ODA_Hidden_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:6]}"
            # GENERIC_ALL / desktop access rights (0x01FF)
            desk = u32.CreateDesktopW(desk_name, None, None, 0, 0x01FF, None)
            if desk:
                class STARTUPINFOW(ctypes.Structure):
                    _fields_ = [
                        ('cb', wt.DWORD), ('lpReserved', wt.LPWSTR), ('lpDesktop', wt.LPWSTR), ('lpTitle', wt.LPWSTR),
                        ('dwX', wt.DWORD), ('dwY', wt.DWORD), ('dwXSize', wt.DWORD), ('dwYSize', wt.DWORD),
                        ('dwXCountChars', wt.DWORD), ('dwYCountChars', wt.DWORD), ('dwFillAttribute', wt.DWORD),
                        ('dwFlags', wt.DWORD), ('wShowWindow', wt.WORD), ('cbReserved2', wt.WORD),
                        ('lpReserved2', wt.LPBYTE), ('hStdInput', wt.HANDLE), ('hStdOutput', wt.HANDLE), ('hStdError', wt.HANDLE),
                    ]

                class PROCESS_INFORMATION(ctypes.Structure):
                    _fields_ = [
                        ('hProcess', wt.HANDLE), ('hThread', wt.HANDLE),
                        ('dwProcessId', wt.DWORD), ('dwThreadId', wt.DWORD),
                    ]

                try:
                    si = STARTUPINFOW()
                    si.cb = ctypes.sizeof(si)
                    si.lpDesktop = desk_name
                    si.dwFlags = 1  # STARTF_USESHOWWINDOW
                    si.wShowWindow = 0  # SW_HIDE
                    pi = PROCESS_INFORMATION()
                    cmd_line = subprocess.list2cmdline(cmd_strs)
                    create_no_window = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                    ok = k32.CreateProcessW(
                        None, cmd_line, None, None, False,
                        create_no_window, None, None, ctypes.byref(si), ctypes.byref(pi)
                    )
                    if ok:
                        try:
                            wait_ms = int(timeout * 1000) if timeout else 0xFFFFFFFF
                            wait_res = k32.WaitForSingleObject(pi.hProcess, wait_ms)
                            if wait_res == 0x00000102:  # WAIT_TIMEOUT
                                k32.TerminateProcess(pi.hProcess, 1)
                                raise subprocess.TimeoutExpired(cmd_strs, timeout)
                            exit_code = wt.DWORD()
                            k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
                            return subprocess.CompletedProcess(cmd_strs, int(exit_code.value), '', '')
                        finally:
                            k32.CloseHandle(pi.hProcess)
                            k32.CloseHandle(pi.hThread)
                finally:
                    u32.CloseDesktop(desk)
        except subprocess.TimeoutExpired:
            raise
        except Exception as hidden_err:
            LOG.debug("Hidden desktop launch fallback to standard subprocess: %s", hidden_err)

    return subprocess.run(
        cmd_strs,
        capture_output=True,
        text=True,
        timeout=timeout,
        **hidden_subprocess_kwargs()
    )


def converter_path():
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[1] / '.env', override=False, encoding='utf-8-sig')
    except Exception:
        pass

    configured = os.environ.get('ODA_CONVERTER')
    if configured:
        path = Path(configured.strip('\'"'))
        if path.is_file():
            return str(path)

    # Search standard installation directories
    candidate_patterns = [
        'C:/Program Files/ODA/ODAFileConverter */ODAFileConverter.exe',
        'C:/Program Files (x86)/ODA/ODAFileConverter */ODAFileConverter.exe',
        'C:/ODA/ODAFileConverter */ODAFileConverter.exe',
        'D:/ODA/ODAFileConverter */ODAFileConverter.exe',
    ]
    all_candidates = []
    for pattern in candidate_patterns:
        try:
            parts = pattern.split('*')
            parent_dir = Path(parts[0])
            if parent_dir.parent.is_dir():
                found = list(parent_dir.parent.glob(parent_dir.name + '*' + parts[1]))
                all_candidates.extend(found)
        except Exception:
            continue

    if all_candidates:
        return str(sorted(all_candidates)[-1])

    which_path = shutil.which('ODAFileConverter.exe') or shutil.which('ODAFileConverter')
    if which_path:
        return str(Path(which_path).resolve())

    return None


def dwg_enabled():
    return (os.environ.get('CAD_FREE_MODE','0')!='1' or os.environ.get('CAD_DWG_ENABLED','0')=='1') and bool(converter_path())


def _is_complete_dxf(path: Path) -> bool:
    """Verify DXF is non-empty, has no ODA .err sibling, contains ENTITIES, and terminates with EOF."""
    if not path.is_file() or path.stat().st_size < 128:
        return False
    err_sibling = path.with_name(path.name + '.err')
    if err_sibling.is_file() and err_sibling.stat().st_size > 0:
        return False
    try:
        size = path.stat().st_size
        with path.open('rb') as f:
            head = f.read(min(size, 65536))
            if size > 4096:
                f.seek(size - 4096)
            else:
                f.seek(0)
            tail = f.read(4096)
        has_entities = (b'ENTITIES' in head) or (size > 65536)
        has_eof = b'EOF' in tail
        return has_entities and has_eof
    except Exception:
        return False


class DWGConverter:

    def __init__(self, oda_path: str | None = None):
        self.oda_path = Path(oda_path) if oda_path else None

    def convert_dwg_to_dxf(
        self,
        input_dir: str,
        output_dir: str,
        *,
        recursive: bool = False,
        file_filter: str = "*.dwg",
    ):
        input_dir = Path(input_dir)
        output_dir = Path(output_dir)

        output_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        # Multi-tier version fallback matrix covering modern and legacy AutoCAD DWGs
        tiers = [
            ("ACAD2018", "0"),
            ("ACAD2018", "1"),
            ("ACAD2013", "1"),
            ("ACAD2010", "1"),
            ("ACAD2007", "1"),
            ("ACAD2004", "1"),
            ("ACAD2000", "1"),
        ]

        rec_flag = "1" if recursive else "0"
        last_error = None
        if self.oda_path and self.oda_path.is_file():
            for version, audit in tiers:
                for old_err in output_dir.glob("*.err"):
                    old_err.unlink(missing_ok=True)
                command = [
                    str(self.oda_path),
                    str(input_dir),
                    str(output_dir),
                    version,
                    "DXF",
                    audit,
                    rec_flag,
                    file_filter,
                ]

                try:
                    result = run_oda_hidden(command, timeout=300)
                    dxf_files = list(output_dir.glob("*.dxf"))
                    if result.returncode == 0 and any(_is_complete_dxf(f) for f in dxf_files):
                        return result.stdout
                    err_text = ''
                    for ef in output_dir.glob("*.err"):
                        err_text += ef.read_text(encoding='utf-8', errors='ignore')
                        ef.unlink(missing_ok=True)
                    for df in dxf_files:
                        if not _is_complete_dxf(df):
                            df.unlink(missing_ok=True)
                    last_error = err_text.strip() or result.stderr or result.stdout or "Incomplete DXF output from ODA"
                except Exception as e:
                    last_error = str(e)

        # Tier fallback: AutoCAD accoreconsole if available (env or auto-detected)
        accore = os.environ.get('AUTOCAD_CORE_CONSOLE', '').strip('\'"')
        if not accore or not Path(accore).is_file():
            try:
                from backend.services.autocad_console_runner import ACORE_CONSOLE_PATH
                if ACORE_CONSOLE_PATH and Path(ACORE_CONSOLE_PATH).is_file():
                    accore = str(ACORE_CONSOLE_PATH)
            except Exception:
                pass
        if accore and Path(accore).is_file():
            dwg_file = next((p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() == '.dwg'), None)
            if dwg_file:
                out_dxf = output_dir / (dwg_file.stem + ".dxf")
                # Try direct _DXFOUT first, then _RECOVER + _DXFOUT if DWG needs repair
                for recover_mode in (False, True):
                    try:
                        out_dxf.unlink(missing_ok=True)
                        scr_file = input_dir / f"convert_{threading.get_ident()}_{uuid.uuid4().hex[:6]}.scr"
                        if recover_mode:
                            scr_content = f'_RECOVER\n"{dwg_file.as_posix()}"\n_DXFOUT\n"{out_dxf.as_posix()}"\n16\n_QUIT\n_Y\n'
                            cmd = [accore, "/s", str(scr_file), "/l", "en-US"]
                        else:
                            scr_content = f'_DXFOUT\n"{out_dxf.as_posix()}"\n16\n_QUIT\n_Y\n'
                            cmd = [accore, "/i", str(dwg_file), "/s", str(scr_file), "/l", "en-US"]
                        scr_file.write_text(scr_content, encoding='ascii', errors='ignore')
                        try:
                            subprocess.run(cmd, capture_output=True, timeout=180, **hidden_subprocess_kwargs())
                        finally:
                            scr_file.unlink(missing_ok=True)
                        if _is_complete_dxf(out_dxf):
                            return "Converted via AutoCAD Core Console"
                    except Exception as acc_err:
                        last_error = str(acc_err)
                        LOG.warning("AutoCAD Core Console fallback (recover=%s) failed: %s", recover_mode, acc_err)

        raise RuntimeError(
            f"ODA conversion failed across all fallback versions (ACAD2018..ACAD2007):\n{last_error}"
        )

    def convert_dxf_to_dwg(
        self,
        input_dir: str,
        output_dir: str
    ):
        input_dir = Path(input_dir)
        output_dir = Path(output_dir)

        output_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        target_ver = os.environ.get('CAD_EXPORT_VERSION', 'ACAD2018').upper()
        tiers = [
            (target_ver, "0"),
            (target_ver, "1"),
            ("ACAD2018", "1"),
            ("ACAD2013", "1"),
            ("ACAD2010", "1"),
        ]

        last_error = None
        for version, audit in tiers:
            command = [
                str(self.oda_path),
                str(input_dir),
                str(output_dir),
                version,
                "DWG",
                audit,
                "1",
                "*.dxf"
            ]

            try:
                result = run_oda_hidden(command, timeout=180)
                dwg_files = list(output_dir.glob("*.dwg"))
                if result.returncode == 0 and any(f.stat().st_size > 0 for f in dwg_files):
                    return result.stdout
                last_error = result.stderr or result.stdout or "No DWG created"
            except Exception as e:
                last_error = str(e)

        raise RuntimeError(
            f"ODA conversion failed from DXF to DWG across all fallback versions:\n{last_error}"
        )
