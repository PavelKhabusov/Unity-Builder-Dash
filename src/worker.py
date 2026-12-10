"""Build worker — runs Unity in background thread."""
import os, signal, subprocess, threading, time, datetime
from gi.repository import GLib
from .constants import TARGET_INFO, SKIP_PATTERNS, STAGE_PATTERNS, PROGRESS_RE, resolve_build_method
from .config import find_apk, get_unity_for_project, APP_DIR
ADB = os.path.expanduser("~/.local/bin/adb") if os.path.exists(os.path.expanduser("~/.local/bin/adb")) else "adb"


def reap_orphan_unity_workers():
    """Kill Unity AssetImportWorkers whose parent editor is gone (they otherwise live for hours), with their shader compilers."""
    victims = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            args = open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="ignore").split("\0")
        except OSError:
            continue
        if "-name" not in args or not any(a.startswith("AssetImportWorker") for a in args) or "-parentPid" not in args:
            continue
        try: parent = int(args[args.index("-parentPid") + 1])
        except (ValueError, IndexError): continue
        if not os.path.exists(f"/proc/{parent}"):
            victims.append(int(pid))
    for pid in victims:
        try:
            kids = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
        except Exception:
            kids = []
        for k in kids + [str(pid)]:
            try: os.kill(int(k), signal.SIGKILL)
            except (ProcessLookupError, ValueError): pass


class BuildWorker:
    def __init__(self, cfg, project, target, log_cb, done_cb, stage_cb, auto_increment=True, log_bulk_cb=None, scripts_only=False, aab=False):
        self.cfg = cfg
        self.unity = get_unity_for_project(cfg, project)
        self.project = project
        self.target = target
        self.log_cb = log_cb
        self.log_bulk_cb = log_bulk_cb
        self.done_cb = done_cb
        self.stage_cb = stage_cb
        self.auto_increment = auto_increment
        self.scripts_only = scripts_only
        self.aab = aab
        self.process = None
        self.cancelled = False
        self.start_time = None

    def start(self):
        self.cancelled = False
        self.start_time = time.time()
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self):
        self.cancelled = True
        if self.process:
            try: os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
            except ProcessLookupError: pass

    def _reap(self):
        """Wait for the editor to quit, then kill it and any AssetImportWorkers it left behind."""
        proc = self.process
        if proc:
            try: proc.wait(timeout=60)
            except Exception:
                try: os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception: pass
        reap_orphan_unity_workers()

    def elapsed_str(self):
        if not self.start_time: return ""
        m, s = divmod(int(time.time() - self.start_time), 60)
        return f"{m}:{s:02d}"

    def _restore_adb(self):
        unity_adb = os.path.join(os.path.dirname(self.unity),
            "Data/PlaybackEngines/AndroidPlayer/SDK/platform-tools/adb")
        adb_hidden = unity_adb + ".disabled"
        if not os.path.exists(unity_adb) and os.path.exists(adb_hidden):
            try: os.rename(adb_hidden, unity_adb)
            except: pass
        try: subprocess.run([ADB, "start-server"], timeout=5, capture_output=True)
        except: pass

    def _save_log(self, lines):
        try:
            with open(self.log_path, "w") as f:
                f.writelines(lines)
            # Keep only last 10 logs per project
            logs_dir = os.path.dirname(self.log_path)
            prefix = self.project["name"] + "_"
            logs = sorted([f for f in os.listdir(logs_dir) if f.startswith(prefix)])
            for old in logs[:-10]:
                os.remove(os.path.join(logs_dir, old))
        except: pass

    def _run(self):
        path = self.project["path"]
        info = TARGET_INFO[self.target]
        method = resolve_build_method(info["method"], self.auto_increment,
                                      self.scripts_only, aab=self.aab)
        build_target = "Android" if self.target == "android" else "iOS"
        cmd = [self.unity, "-quit", "-batchmode",
               "-buildTarget", build_target,        # pre-set target, skip platform switch
               "-disable-assembly-updater",         # skip API updater
               "-accept-apiupdate",                 # auto-accept updates
               "-DisableDirectConnection",          # skip ADB device scan
               "-skipMissingProjectID",             # skip cloud project ID check
               "-skipMissingUPID",                  # skip Unity analytics check
               "-projectPath", path,
               "-executeMethod", method, "-logFile", "-"]

        lock = os.path.join(path, "Temp", "UnityLockfile")
        if os.path.exists(lock): os.remove(lock)

        # Hide Unity's adb to skip 2+ min device scan (only if project opts in)
        unity_adb = os.path.join(os.path.dirname(self.unity),
            "Data/PlaybackEngines/AndroidPlayer/SDK/platform-tools/adb")
        adb_hidden = unity_adb + ".disabled"
        # Restore if left from interrupted build
        if not os.path.exists(unity_adb) and os.path.exists(adb_hidden):
            try: os.rename(adb_hidden, unity_adb)
            except: pass
        adb_was_hidden = False
        hide_adb = self.project.get("hide_adb", False)
        if hide_adb:
            try:
                if os.path.exists(unity_adb):
                    os.rename(unity_adb, adb_hidden)
                    adb_was_hidden = True
            except: pass
        # Kill system adb ONLY when Unity's own adb is in play (hide_adb=False).
        # If we hid Unity's adb above, there's no conflict — system adb can
        # keep running through the build, and UBD's device-tab polling won't
        # eat 2s cold-start penalties on every other tick.
        if not hide_adb:
            try: subprocess.run([ADB, "kill-server"], timeout=3, capture_output=True)
            except: pass

        GLib.idle_add(self.log_cb, f"  {path}\n\n")

        build_ok = False
        build_failed = False
        full_log = []

        # Prepare log file
        logs_dir = os.path.join(APP_DIR, "logs")
        os.makedirs(logs_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_path = os.path.join(logs_dir, f"{self.project['name']}_{ts}.log")

        # Batch stdout lines at ~20 Hz to keep the GTK main thread from
        # drowning in per-line idle_add calls (tens of thousands per build
        # freeze the app when the tab is restored).
        import time as _t
        pending = []
        last_flush = [0.0]
        def flush():
            if not pending: return
            batch = pending[:]
            pending.clear()
            last_flush[0] = _t.monotonic()
            bulk = self.log_bulk_cb
            cb = self.log_cb
            def _deliver(lines=batch):
                try:
                    if bulk is not None:
                        bulk(lines)
                    elif cb is not None:
                        for ln in lines:
                            try: cb(ln)
                            except Exception: pass
                except Exception: pass
                return False
            GLib.idle_add(_deliver)

        try:
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, preexec_fn=os.setsid)
            for line in self.process.stdout:
                if self.cancelled: break
                full_log.append(line)
                s = line.strip()
                if not s: continue

                # Detect build result from log (more reliable than exit code)
                if "[Build] OK" in s: build_ok = True
                if "[Build] FAILED" in s or "Scripts have compiler errors" in s or "Aborting batchmode" in s:
                    build_failed = True

                # Stop reading once build result is known
                if build_ok or build_failed:
                    self._reap()
                    try:
                        el = self.elapsed_str()
                        if build_ok and not self.cancelled:
                            # Wait for APK to appear
                            import time as _time
                            apk = None
                            for _ in range(10):
                                try:
                                    apk = find_apk(self.project)
                                    if apk and os.path.isfile(apk):
                                        break
                                except OSError:
                                    pass
                                _time.sleep(1)
                            try:
                                sz = f" ({os.path.getsize(apk)/(1024*1024):.0f} MB)" if apk else ""
                            except OSError:
                                sz = ""
                            GLib.idle_add(self.log_cb, f"\n  Done!{sz} {el}\n")
                            GLib.idle_add(self.done_cb, True)
                        elif not self.cancelled:
                            GLib.idle_add(self.log_cb, f"\n  Failed {el}\n")
                            GLib.idle_add(self.done_cb, False)
                    except Exception as e:
                        GLib.idle_add(self.log_cb, f"\n  Done! {self.elapsed_str()}\n")
                        GLib.idle_add(self.done_cb, build_ok)
                    self._save_log(full_log)
                    self._restore_adb()
                    return

                if any(p in s for p in SKIP_PATTERNS): continue
                for pat, lbl in STAGE_PATTERNS:
                    if pat in s:
                        # Don't go backwards in stages (e.g. Asset Pipeline Refresh)
                        if lbl:
                            try:
                                stage_num = int(lbl.split("/")[0].replace("(", ""))
                                if stage_num < getattr(self, '_current_stage', 0):
                                    break
                                self._current_stage = stage_num
                            except (ValueError, IndexError):
                                pass
                        GLib.idle_add(self.stage_cb, lbl or s, -1.0)
                        break
                pm = PROGRESS_RE.search(s)
                if pm:
                    c, t = int(pm.group(1)), int(pm.group(2))
                    if t > 0: GLib.idle_add(self.stage_cb, None, min(c/t, 1.0))
                pending.append(line)
                if _t.monotonic() - last_flush[0] >= 0.05:
                    flush()

            flush()
            self.process.wait()
        except Exception as e:
            GLib.idle_add(self.log_cb, f"\n  Error: {e}\n")
        finally:
            flush()
            self._reap()
            self._save_log(full_log)
            self._restore_adb()

        el = self.elapsed_str()
        success = build_ok and not build_failed and not self.cancelled

        if self.cancelled:
            GLib.idle_add(self.done_cb, False)
        elif success:
            apk = find_apk(self.project)
            sz = f" ({os.path.getsize(apk)/(1024*1024):.0f} MB)" if apk else ""
            GLib.idle_add(self.log_cb, f"\n  Done!{sz} {el}\n")
            GLib.idle_add(self.done_cb, True)
        else:
            code = self.process.returncode if self.process else -1
            GLib.idle_add(self.log_cb, f"\n  Failed (exit {code}) {el}\n")
            GLib.idle_add(self.done_cb, False)
