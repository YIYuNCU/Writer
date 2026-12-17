import argparse
import os
import socket
from contextlib import contextmanager, suppress

import uvicorn

HOST = "127.0.0.1"


def bind(port):
    for candidate in [*range(port, min(port + 21, 65536)), 0]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((HOST, candidate))
            return sock
        except OSError as exc:
            sock.close()
            if not candidate:
                raise
            if candidate == port:
                print(f"端口 {port} 不可用 ({exc})，正在选择备用端口…", flush=True)


@contextmanager
def instance(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "writer.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                f"无法锁定数据目录 {directory}，请检查 Writer 是否已启动"
            ) from exc
        yield


class Server(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            print(f"Writer: http://{HOST}:{self.config.port}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    port = parser.parse_args().port
    if not 1 <= port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    with bind(port) as sock, suppress(KeyboardInterrupt):
        cfg = uvicorn.Config("app.main:app", host=HOST, port=sock.getsockname()[1])
        Server(cfg).run(sockets=[sock])


if __name__ == "__main__":
    main()
