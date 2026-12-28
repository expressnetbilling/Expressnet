#!/usr/bin/env python3
"""Minimal dependency-free RouterOS API connectivity check through the relay.

Example (run from the *main backend Railway service* shell):
  ROUTER_API_HOST=sstp-relay.railway.internal ROUTER_API_USER=api-user \
  ROUTER_API_PASSWORD='...' python3 test_api.py
"""
import hashlib
import os
import socket
import ssl
import sys

HOST = os.getenv("ROUTER_API_HOST", "sstp-relay.railway.internal")
PORT = int(os.getenv("ROUTER_API_PORT", "8728"))
USER = os.getenv("ROUTER_API_USER", "")
PASSWORD = os.getenv("ROUTER_API_PASSWORD", "")
TIMEOUT = float(os.getenv("ROUTER_API_TIMEOUT", "10"))
USE_TLS = os.getenv("ROUTER_API_TLS", "false").lower() in {"1", "true", "yes"}
VERIFY_TLS = os.getenv("ROUTER_API_TLS_VERIFY", "false").lower() in {"1", "true", "yes"}


def encode_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    if length < 0x4000:
        return (length | 0x8000).to_bytes(2, "big")
    if length < 0x200000:
        return (length | 0xC00000).to_bytes(3, "big")
    if length < 0x10000000:
        return (length | 0xE0000000).to_bytes(4, "big")
    return b"\xf0" + length.to_bytes(4, "big")


def read_exact(sock: socket.socket, count: int) -> bytes:
    result = b""
    while len(result) < count:
        block = sock.recv(count - len(result))
        if not block:
            raise ConnectionError("router closed the API socket")
        result += block
    return result


def read_length(sock: socket.socket) -> int:
    first = read_exact(sock, 1)[0]
    if first < 0x80:
        return first
    if first < 0xC0:
        return ((first & 0x3F) << 8) + read_exact(sock, 1)[0]
    if first < 0xE0:
        return ((first & 0x1F) << 16) + int.from_bytes(read_exact(sock, 2), "big")
    if first < 0xF0:
        return ((first & 0x0F) << 24) + int.from_bytes(read_exact(sock, 3), "big")
    if first == 0xF0:
        return int.from_bytes(read_exact(sock, 4), "big")
    raise ValueError("invalid RouterOS API word length")


def send_sentence(sock: socket.socket, *words: str) -> None:
    for word in words:
        data = word.encode()
        sock.sendall(encode_length(len(data)) + data)
    sock.sendall(b"\x00")


def read_sentence(sock: socket.socket) -> list[str]:
    words = []
    while True:
        size = read_length(sock)
        if size == 0:
            return words
        words.append(read_exact(sock, size).decode(errors="replace"))


def read_reply(sock: socket.socket) -> tuple[str, dict[str, str]]:
    attributes: dict[str, str] = {}
    while True:
        sentence = read_sentence(sock)
        if not sentence:
            continue
        reply = sentence[0]
        for item in sentence[1:]:
            if item.startswith("=") and "=" in item[1:]:
                key, value = item[1:].split("=", 1)
                attributes[key] = value
        if reply in {"!done", "!trap", "!fatal"}:
            return reply, attributes


def main() -> int:
    if not USER or not PASSWORD:
        print("ROUTER_API_USER and ROUTER_API_PASSWORD are required.", file=sys.stderr)
        return 64
    try:
        sock = socket.create_connection((HOST, PORT), timeout=TIMEOUT)
        if USE_TLS:
            context = ssl.create_default_context() if VERIFY_TLS else ssl._create_unverified_context()
            sock = context.wrap_socket(sock, server_hostname=HOST if VERIFY_TLS else None)
        sock.settimeout(TIMEOUT)
        send_sentence(sock, "/login", f"=name={USER}", f"=password={PASSWORD}")
        result, attrs = read_reply(sock)
        if result == "!done" and not attrs.get("ret"):
            print(f"OK: authenticated to RouterOS API at {HOST}:{PORT}")
            return 0
        challenge = attrs.get("ret")
        if result != "!done" or not challenge:
            raise RuntimeError(f"login failed: {result} {attrs}")
        response = "00" + hashlib.md5(b"\x00" + PASSWORD.encode() + bytes.fromhex(challenge)).hexdigest()
        send_sentence(sock, "/login", f"=name={USER}", f"=response={response}")
        result, attrs = read_reply(sock)
        if result != "!done":
            raise RuntimeError(f"legacy login failed: {result} {attrs}")
        print(f"OK: authenticated to RouterOS API at {HOST}:{PORT}")
        return 0
    except Exception as exc:
        print(f"FAIL: cannot use RouterOS API at {HOST}:{PORT}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

