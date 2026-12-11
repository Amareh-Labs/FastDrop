"""Local IPv4 network interface detection for Wi-Fi, Ethernet, and Hotspot."""

from __future__ import annotations

import ipaddress
import re
import socket
import subprocess
from dataclasses import dataclass
from typing import List


@dataclass(frozen=True)
class LocalInterface:
    ip: str
    netmask: str
    broadcast: str
    network_cidr: str
    label: str
    is_hotspot: bool = False
    is_wifi: bool = False


_VIRTUAL_OR_VPN = (
    "vmware",
    "virtualbox",
    "vethernet",
    "wsl",
    "docker",
    "hyper-v",
    "tun",
    "tap",
    "ppp",
    "wireguard",
    "hiddify",
    "sing-box",
    "nord",
    "proton",
    "v2ray",
)


def _is_usable_lan_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        return False
    return addr.is_private


def _make_iface(ip_str: str, mask_str: str, label: str) -> LocalInterface | None:
    low = label.lower()
    if any(v in low for v in _VIRTUAL_OR_VPN):
        return None
    if not _is_usable_lan_ip(ip_str):
        return None
    try:
        iface = ipaddress.IPv4Interface(f"{ip_str}/{mask_str}")
    except ValueError:
        iface = ipaddress.IPv4Interface(f"{ip_str}/24")
    net = iface.network
    if net.prefixlen >= 31:
        return None
    is_hotspot = (
        ip_str.startswith("192.168.137.")
        or ip_str.startswith("192.168.43.")
        or "local area connection*" in low
    )
    is_wifi = ("wi-fi" in low or "wlan" in low or "wireless" in low) and not is_hotspot
    return LocalInterface(
        ip=ip_str,
        netmask=str(net.netmask),
        broadcast=str(net.broadcast_address),
        network_cidr=str(net),
        label=label,
        is_hotspot=is_hotspot,
        is_wifi=is_wifi,
    )


def get_local_interfaces() -> List[LocalInterface]:
    """Return active private IPv4 interfaces (Wi-Fi, Hotspot, Ethernet)."""
    results: List[LocalInterface] = []
    seen_ips: set[str] = set()

    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        raw = subprocess.check_output(
            ["ipconfig"],
            startupinfo=si,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).decode("utf-8", errors="ignore")

        current_adapter = "شبکه محلی"
        current_ip: str | None = None
        current_mask: str | None = None

        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if not line.startswith(" ") and line.rstrip().endswith(":"):
                if current_ip:
                    iface = _make_iface(current_ip, current_mask or "255.255.255.0", current_adapter)
                    if iface and iface.ip not in seen_ips:
                        seen_ips.add(iface.ip)
                        results.append(iface)
                current_adapter = line.rstrip(": \r\n")
                current_ip = None
                current_mask = None
                continue

            if "IPv4" in line or "IP Address" in line:
                m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                if m:
                    current_ip = m.group(1)
            elif "Subnet Mask" in line:
                m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                if m:
                    current_mask = m.group(1)

        if current_ip:
            iface = _make_iface(current_ip, current_mask or "255.255.255.0", current_adapter)
            if iface and iface.ip not in seen_ips:
                seen_ips.add(iface.ip)
                results.append(iface)
    except Exception:
        pass

    if not results:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip_str = info[4][0]
                iface = _make_iface(ip_str, "255.255.255.0", "شبکه محلی")
                if iface and iface.ip not in seen_ips:
                    seen_ips.add(iface.ip)
                    results.append(iface)
        except Exception:
            pass

    def priority(item: LocalInterface) -> tuple[int, str]:
        if item.is_wifi or item.is_hotspot:
            return (0, item.ip)
        if "ethernet" in item.label.lower():
            return (1, item.ip)
        return (2, item.ip)

    results.sort(key=priority)
    return results


def is_wifi_connected(interfaces: List[LocalInterface]) -> bool:
    return any(i.is_wifi for i in interfaces)


def get_scan_targets(interfaces: List[LocalInterface]) -> List[str]:
    """Generate candidate /24 host IPs for active non-virtual interfaces."""
    candidates: List[str] = []
    seen: set[str] = set()
    own_ips = {i.ip for i in interfaces}

    for iface in interfaces:
        try:
            net = ipaddress.IPv4Network(iface.network_cidr, strict=False)
            if net.prefixlen < 24:
                net = ipaddress.IPv4Network(f"{iface.ip}/24", strict=False)
            for host in net.hosts():
                h = str(host)
                if h not in own_ips and h not in seen:
                    seen.add(h)
                    candidates.append(h)
        except ValueError:
            continue
    return candidates
