"""One-shot local process, UTF-8 JSON on stdin/stdout. No socket, HTTP server, or implicit data path."""

import argparse
import sqlite3
import sys
from pathlib import Path

from . import VERSION
from .backup import backup, restore
from .db import Invalid, decode, encode, fields, install, open_store, rebind, require, verify, write_private
from .legacy import project, stage
from .sync import batch, resume
from .views import read


def request(db, context, body):
    fields(body, ("method", "params"))
    require(isinstance(body["params"], dict))
    if body["method"] == "sync":
        fields(body["params"], ("events",))
        verify(db, context)
        return batch(db, context, body["params"]["events"])
    return read(db, context, body["method"], **body["params"])


def main():
    parser = argparse.ArgumentParser(prog="keepcore")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)
    scoped = ("init", "rebind", "call", "export-profile", "resume")
    for name in (*scoped, "stage", "project", "backup", "restore"):
        cmd = sub.add_parser(name)
        cmd.add_argument("folder", type=Path)
        if name in scoped:
            for key in ("owner", "instance", "generation"):
                cmd.add_argument("--" + key, required=True)
        if name == "init":
            cmd.add_argument("--contiguous", action="store_true")
            cmd.add_argument("--isolate", action="store_true")
        if name in ("backup", "restore", "stage", "export-profile"):
            cmd.add_argument("path", type=Path)
        if name == "backup":
            cmd.add_argument("--base", type=Path)
        if name == "restore":
            cmd.add_argument("--delta", type=Path)
    args = parser.parse_args()
    action = args.command
    if action == "restore":
        return restore(args.path, args.folder, delta=args.delta)
    context = {}
    if action in scoped:
        context = {"owner": args.owner, "instance": args.instance, "generation": args.generation, "private": True}
    if action == "init":
        install(args.folder, context, contiguous=args.contiguous, stage=args.isolate)
        return {"installed": VERSION, "isolated": args.isolate}
    with open_store(args.folder) as db:
        if action == "resume":
            return resume(db, context)
        if action == "export-profile":
            require(args.path.name.endswith(".profile.json"), "profile_suffix")
            profile = read(db, context, "profile")
            write_private(args.path, encode(profile).encode())
            return {"version": profile["version"], "rev": profile["rev"]}
        if action == "rebind":
            rebind(db, context)
            return {"bound": True}
        if action == "stage":
            return stage(db, args.path)
        if action == "project":
            return project(db)
        if action == "backup":
            return backup(db, args.path, base=args.base)
        data = sys.stdin.buffer.read(4_194_305)
        require(len(data) <= 4_194_304, "request_size")
        return request(db, context, decode(data))


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write((encode(main()) + "\n").encode("utf-8"))
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError, OSError, sqlite3.Error) as exc:
        code = str(exc) if isinstance(exc, Invalid) else type(exc).__name__
        print(encode({"error": code}), file=sys.stderr)
        sys.exit(1)
