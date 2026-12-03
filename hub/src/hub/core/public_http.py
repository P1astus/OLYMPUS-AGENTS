"""Resolve public HTTP destinations before opening a connection."""

import asyncio
import ipaddress
import socket


async def resolve_global_ip(host: str, port: int) -> str:
    addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(item[4][0]) for item in addresses]
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        raise ValueError("The destination must resolve only to public IP addresses.")
    return str(ips[0])
