"""Serve one Live connection at a time on a long-lived inference engine."""

import asyncio
import contextlib
import importlib
import json
import os
import queue
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import backends
import runtime_files
import wire

sys.dont_write_bytecode = True


def options(run):  # settings can change between sessions without a restart
    p = run / "options.json"
    return json.loads(p.read_text()) if p.exists() else {}


class Quiet:
    """A client that sends no input during warm-up."""

    def send(self, *a):
        return 0

    def recv(self, ms):
        time.sleep(ms / 1e3)

    def rtt(self):
        return 0

    def waiting(self):
        return 0


def reload_code(backend):
    """Reload only modules in use. A subclass must see the new base class."""
    for name in (*runtime_files.MODULES, backend.__name__, *runtime_files.COMPACT_MODULES):
        if name in sys.modules:
            importlib.reload(sys.modules[name])


def version():
    root = Path(__file__).parent
    files = (root / name for name in runtime_files.reload_files(compact=True))
    return tuple(p.stat().st_mtime_ns for p in files if p.is_file())


async def touch(p):
    """Shows that somebody is connected; without that the server stops by itself after a while."""
    while True:
        p.touch()
        await asyncio.sleep(5)


async def hear(run, s):
    """Connects a session's sound to ears.py and its sentences to the session."""
    if not (run / "ears.sock").exists():
        return None
    r, w = await asyncio.open_unix_connection(str(run / "ears.sock"))
    w.write(b"\0\0\0\0")
    loop = asyncio.get_running_loop()
    s.o["audio"] = lambda t, b: loop.call_soon_threadsafe(
        w.write, len(b[4:]).to_bytes(4, "little") + b[4:]
    )  # (number, time, samples) -> (time, samples)

    async def back():
        try:
            while line := await r.readline():
                m = json.loads(line)
                if "sentence" in m:
                    s.heard(m)
                else:
                    s.link.send(wire.LOG, wire.ctrl(words=m["words"]))
        finally:
            w.close()

    return asyncio.create_task(back())


async def main(run, argv, *, backend=None, wait_for_go=True):
    if backend is None:
        backend = backends.load(os.environ.get("LIVE_ENGINE", "vllm"))
    net = wire.Net(os.environ["LIVENET"])
    listener = net.listen(int(os.environ.get("LIVE_PORT", "9000")))
    links = queue.Queue()
    serving = False
    if not listener:
        sys.exit(f"cannot listen on port {os.environ.get('LIVE_PORT', '9000')}")

    relay_lock = threading.Lock()
    active_relay = {"session": None, "epoch": 0, "record": None}
    relay_records: dict[int, dict] = {}
    main_loop = asyncio.get_running_loop()

    def _get_relay_epoch() -> int:
        with relay_lock:
            return int(active_relay["epoch"]) if active_relay["session"] is not None else 0

    def _begin_close_relay(expected_epoch: int) -> tuple[str, object]:
        with relay_lock:
            cur_sess = active_relay["session"]
            cur_epoch = active_relay["epoch"]
            if expected_epoch == 0:
                # No session was active when snapshot was taken; never touch a newly opened session.
                return ("ok", None) if cur_sess is None else ("mismatch", None)
            rec = relay_records.get(expected_epoch)
            if rec is None:
                return ("ok", None) if cur_sess is None else ("mismatch", None)
            if rec["closed_ev"].is_set():
                return ("ok" if rec["closed_ok"] else "failed", None)
            if cur_sess is not rec["session"] or cur_epoch != expected_epoch:
                return ("mismatch", None)
            sess = rec["session"]

        def _wake():
            sess.closed = True
            sess.wake.set()

        try:
            main_loop.call_soon_threadsafe(_wake)
        except RuntimeError:
            return ("failed", None)
        return ("wait", rec)

    def _wait_close_relay(rec) -> bool:
        if not isinstance(rec, dict):
            return False
        if not rec["closed_ev"].wait(timeout=2.0):
            return False
        return bool(rec["closed_ok"])

    hub_srv = None
    raw_hub_port = os.environ.get("LIVE_HUB_PORT", "").strip()
    hub_auto = os.environ.get("LIVE_HUB_AUTO", "").strip().lower() in ("1", "true", "yes")
    if raw_hub_port and raw_hub_port != "0":
        try:
            hub_port = int(raw_hub_port)
        except ValueError:
            sys.exit(f"invalid LIVE_HUB_PORT: {raw_hub_port!r}")
        if hub_port > 0:
            live_key = os.environ.get("LIVE_KEY", "").strip()
            if not live_key:
                sys.exit("LIVE_HUB_PORT requires LIVE_KEY")
            import hub as hub_mod

            hub_bind = os.environ.get("LIVE_HUB_BIND", os.environ.get("LIVE_BIND", "127.0.0.1")).strip() or "127.0.0.1"
            raw_api_port = os.environ.get("LIVE_HUB_API_PORT", "9010").strip() or "9010"
            try:
                hub_api_port = int(raw_api_port)
            except ValueError:
                sys.exit(f"invalid LIVE_HUB_API_PORT: {raw_api_port!r}")
            try:
                hub_srv = hub_mod.HubServer(
                    agent_bind=hub_bind,
                    agent_port=hub_port,
                    live_key=live_key,
                    api_port=hub_api_port,
                    get_relay_epoch=_get_relay_epoch,
                    begin_release_relay=_begin_close_relay,
                    wait_release_relay=_wait_close_relay,
                )
                hub_srv.start()
                print(
                    f"hub ready: agents on {hub_mod.format_host_port(hub_srv.agent_bind, hub_srv.agent_port)}, "
                    f"control API on {hub_srv.api_url}",
                    flush=True,
                )
            except (OSError, ValueError) as exc:
                hub_srv = None
                if hub_auto:
                    print(f"WARNING: reverse hub not started ({exc}); continuing relay only", flush=True)
                else:
                    sys.exit(f"failed to start reverse hub: {exc}")

    def _stop_hub():
        if hub_srv is not None:
            hub_srv.stop()

    prev_sigterm = None
    if hub_srv is not None and hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        def _on_term(_sig, _frame):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, _on_term)

    def accept():
        while True:
            l = net.accept(listener, 1000)
            if l is None:
                continue
            if serving:
                links.put(l)
            else:
                l.send(wire.LOG, wire.ctrl(error="the model is still loading"))
                time.sleep(0.3)
                l.close()

    threading.Thread(target=accept, daemon=True).start()
    try:
        while wait_for_go and not (run / "go").exists():
            await asyncio.sleep(0.1)
        t0 = time.time()
        async with backend.client(argv) as engine:
            sizes = [tuple(x) for x in options(run).get("sizes", [[1920, 1088]])]
            while True:
                try:
                    opts = options(run)
                    cls, frames = backend.bind(engine, opts)
                    await cls.warm(engine, frames, sizes, opts, Quiet())
                    break
                except Exception:
                    if not backend.retry_warmup:
                        raise
                    import traceback

                    traceback.print_exc()
                    print("warm-up failed; waiting for new code", flush=True)
                    before = version()
                    while version() == before:
                        await asyncio.sleep(0.3)
                    await asyncio.sleep(0.3)
                    reload_code(backend)
            ears_p = None

            async def ears_up():  # speech to text, its own process on the same GPU; only now, so that the engine measured an empty GPU
                nonlocal ears_p
                import subprocess

                me, sock = Path(__file__).parent / "ears.py", run / "ears.sock"
                if not os.environ.get("ASR_DIR") or (
                    ears_p and ears_p.poll() is None and ears_p.m == me.stat().st_mtime
                ):
                    return
                if ears_p:
                    ears_p.kill()
                    ears_p.wait()
                sock.unlink(missing_ok=True)
                ears_p = subprocess.Popen([sys.executable, str(me), str(sock)])
                ears_p.m = me.stat().st_mtime
                t = time.time()
                while not sock.exists() and ears_p.poll() is None and time.time() - t < 240:
                    await asyncio.sleep(0.2)

            await ears_up()
            serving = True
            (run / "ready").write_text(f"{time.time() - t0:.0f}")
            print(f"ready after {time.time() - t0:.0f} s", flush=True)
            k = 0
            while True:
                try:
                    link = links.get_nowait()
                except queue.Empty:
                    await ears_up()
                    await asyncio.sleep(0.02)
                    continue
                k += 1
                reload_code(backend)
                o = options(run)
                print(f"session {k}: round trip {link.rtt():.1f} ms, options {o}", flush=True)
                cls, frames = backend.bind(engine, o, frames)
                s = cls(engine, link, frames, o)
                live_log = run / f"active_session{k:05d}.json"
                s._live_log_path = live_log
                sess_rec = {"session": s, "epoch": k, "closed_ev": threading.Event(), "closed_ok": False}
                with relay_lock:
                    active_relay["session"] = s
                    active_relay["epoch"] = k
                    active_relay["record"] = sess_rec
                    relay_records[k] = sess_rec
                    if len(relay_records) > 32:
                        for old_k in sorted(relay_records)[:-32]:
                            if relay_records[old_k]["closed_ev"].is_set():
                                del relay_records[old_k]
                link_closed_ok = False
                try:
                    try:
                        ears = await hear(run, s)
                    except OSError:
                        if not s.optional_audio:
                            raise
                        print("Speech recognition unavailable", flush=True)
                        ears = None
                    beat = asyncio.create_task(touch(run / "active"))

                    async def newest():  # a new connection (it knows the key) takes over: the old one may be dead without having said so
                        while links.empty() and not s.closed:
                            await asyncio.sleep(0.02)
                        s.closed = True
                        s.wake.set()

                    over = asyncio.create_task(newest())
                    try:
                        await s.run()
                    except Exception:
                        import traceback

                        traceback.print_exc()
                        s.closed = True
                    beat.cancel()
                    over.cancel()
                    if ears:
                        ears.cancel()
                    if s.dumping:
                        await asyncio.gather(*s.dumping, return_exceptions=True)
                    # Only complete logs may be picked up by the launcher.
                    log = run / f"session{k:05d}.json"
                    if s.timestamp_logs and o.get("timestamp_logs"):
                        log = run / f"session{time.time_ns()}.json"
                    tmp = log.with_suffix(".tmp")
                    tmp.write_text(json.dumps(s.log))
                    tmp.replace(log)
                    with contextlib.suppress(OSError):
                        live_log.unlink(missing_ok=True)
                    print(f"session {k} over: {len(s.log)} entries", flush=True)
                    await asyncio.sleep(0.5)
                finally:
                    with contextlib.suppress(OSError):
                        live_log.unlink(missing_ok=True)
                    with contextlib.suppress(OSError):
                        live_log.with_suffix(".tmp").unlink(missing_ok=True)
                    try:
                        link.close()
                        link_closed_ok = True
                    except Exception:
                        link_closed_ok = False
                    with relay_lock:
                        sess_rec["closed_ok"] = link_closed_ok
                        if active_relay["session"] is s:
                            active_relay["session"] = None
                            active_relay["record"] = None
                    sess_rec["closed_ev"].set()
    finally:
        _stop_hub()
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2:]))
