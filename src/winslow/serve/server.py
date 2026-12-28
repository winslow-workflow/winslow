"""The uvicorn server of a serve process (see ServeApp). Requires the [serve] extra."""

import signal
import threading

import uvicorn
from uvicorn.config import STARTUP_FAILURE


def _exit_on_sigterm(signum, frame):
    """End the process through SystemExit, so the finally blocks of the caller
    run. A second SIGTERM must not interrupt that cleanup."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(128 + signum)


class HttpServer(uvicorn.Server):
    """The uvicorn server of one ServeApp. The shutdown ends the client
    streams before uvicorn waits for the connections. An open stream holds
    its connection until the client leaves, and uvicorn cancels that request
    at the graceful timeout with an error log."""

    def __init__(self, serve_app, **config):
        super().__init__(uvicorn.Config(serve_app.starlette(), **config))
        self.serve_app = serve_app

    def run(self, sockets=None):
        # uvicorn restores this handler after its shutdown and raises the
        # captured SIGTERM again. The default handler kills the process before
        # the drain and the flush (see Orchestrator._handle_serve). Python
        # accepts a handler on the main thread only.
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _exit_on_sigterm)
        try:
            super().run(sockets)
        except KeyboardInterrupt:
            # uvicorn raises the captured Ctrl+C again once the loop has stopped.
            pass
        # uvicorn logs the bind error itself. The exit code is the one uvicorn.run uses.
        if not self.started:
            raise SystemExit(STARTUP_FAILURE)

    async def shutdown(self, sockets=None):
        self.serve_app.close_streams()
        await super().shutdown(sockets)
