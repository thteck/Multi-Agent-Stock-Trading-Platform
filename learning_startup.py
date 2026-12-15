"""Windows sign-in entry point for DR1 recovery, simulation and cloud sync."""
import argparse
from contextlib import closing
import ctypes
from datetime import datetime
from http.client import HTTPException
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.error import HTTPError
from uuid import UUID

import learning
import learning_restore as restore
import learning_sync as sync


ROOT = learning.ROOT
PROJECT = Path(__file__).resolve().parent


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def protect(data, decrypt=False):
    """Windows DPAPI, current user only, no interaction at sign-in."""
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    buffer = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buffer))
    dest = Blob()
    if not operation(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dest)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        kernel.LocalFree(ctypes.c_void_p(dest.data))


def profile():
    return Path(os.environ["LOCALAPPDATA"]) / "DR1Learning" / "supabase.dpapi"


def log(event):
    with (ROOT / "startup.log").open("a", encoding="utf-8") as stream:
        print(datetime.now().isoformat(timespec="seconds"), event, file=stream)


def configure(path):
    url, key = sync.credentials(path)
    request = sync.connect(url, key)
    identity = ROOT / "mirror-id.txt"
    source = str(UUID(identity.read_text().strip())) if identity.exists() else None
    if not source:
        if (ROOT / "experiments.sqlite3").exists():
            raise ValueError("Restore mirror-id.txt before linking an existing database")
        rows = request("select=source_id&kind=eq.checkpoint&run_id=gt.0&limit=1000")
        sources = {str(UUID(row["source_id"])) for row in rows}
        if len(sources) != 1:
            raise ValueError("Supply the original mirror-id.txt to choose one archive")
        source = sources.pop()
    if not request(f"select=run_id&source_id=eq.{source}&kind=eq.checkpoint&run_id=gt.0&limit=1"):
        raise ValueError("No matching Supabase archive")
    saved = json.dumps(dict(url=url, key=key, source=source)).encode()
    target = profile()
    target.parent.mkdir(parents=True, exist_ok=True)
    encrypted = protect(saved)
    if protect(encrypted, decrypt=True) != saved:
        raise ValueError("Could not verify protected configuration")
    temp = target.with_suffix(".tmp")
    temp.write_bytes(encrypted)
    temp.replace(target)
    print("Verified archive and saved credentials for this Windows user.")


def should_resume(state):
    return (state["state"] == "running" and not state.get("test")
            and state["version"] == learning.version()
            and (not state["limit"] or state["cycles"] < state["limit"]))


def launch(script, *args):
    # Keep account collection and trade execution entirely outside this launcher.
    return subprocess.Popen([sys.executable, str(PROJECT / script), *args],
                            cwd=PROJECT, creationflags=subprocess.CREATE_NO_WINDOW,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def recover(request, source):
    identity = ROOT / "mirror-id.txt"
    if identity.exists() and str(UUID(identity.read_text().strip())) != source:
        raise ValueError("Different local archive")
    if not identity.exists() and (ROOT / "experiments.sqlite3").exists():
        raise ValueError("Missing identity for existing database")
    if not identity.exists():
        identity.write_text(source, encoding="ascii")
    try:
        lock = learning.worker_lock()
    except ValueError:
        # An existing trainer owns its in-memory optimizer until stopped.
        log("Trainer already active. Skipping restore.")
        return
    with closing(lock), closing(learning.database()) as db:
        restored = restore.reconcile(request, db, source)
        state = learning.latest(db)
        log(f"Restored runs {restored}. Active run {state['id']} at cycle {state['cycles']}.")
        if not should_resume(state):
            log("Left trainer idle. Check the stored run state, cycle limit and code version.")
            return
        development, checkpoint = learning.load(db, state)
        if not development or not checkpoint["optimizers"]:
            raise ValueError("Incomplete training data")
    process = launch("learning.py", "resume")
    time.sleep(2)
    if process.poll() is not None:
        raise RuntimeError("Training did not restart")
    log(f"Resumed training, PID {process.pid}.")


def startup():
    config = json.loads(protect(profile().read_bytes(), decrypt=True))
    source = str(UUID(config["source"]))
    request = sync.connect(config["url"], config["key"])
    with closing(sqlite3.connect(ROOT / "sync-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            log("Another sync worker is active. No second worker started.")
            return
        delay = 15
        while True:
            try:
                recover(request, source)
                break
            except (OSError, HTTPException) as exc:
                if isinstance(exc, HTTPError) and exc.code < 500 and exc.code not in (408, 429):
                    raise
                log(f"Waiting for recovery connection. Retrying in {delay}s.")
                time.sleep(delay)
                delay = min(300, delay * 2)
        launch("dashboard.py", "--port", "8765")
        with closing(sqlite3.connect((ROOT / "experiments.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            log("Starting Supabase sync.")
            sync.watch(request, db, source, backup=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true")
    parser.add_argument("--credentials-file", type=Path)
    args = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    if args.configure:
        configure(args.credentials_file)
    else:
        try:
            startup()
        except Exception as exc:
            # Never write a URL, credential, server response or training payload to the log.
            log(f"Startup stopped: {type(exc).__name__}. Check archive, credentials and recovery logs.")
            raise
