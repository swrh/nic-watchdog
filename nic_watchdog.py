#!/usr/bin/env python3
"""NIC watchdog for r8169 silent-hang recovery.

Must be run as root: soft-reset (`ip link`) and hard-reset (`modprobe`)
remediation steps require root privileges. The systemd unit runs this
directly as root; there is no in-script privilege escalation.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import subprocess
import sys
import time

log = logging.getLogger("nic-watchdog")

_shutdown = False


def _handle_signal(signum: int, frame) -> None:
    global _shutdown
    _shutdown = True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--iface", default="enp6s0", help="Network interface to monitor (default: %(default)s)")
    parser.add_argument(
        "--gateway",
        default=None,
        help="Gateway IP to ping. Default: auto-detected dynamically from `ip route show default`, "
        "caching the last known gateway across DHCP lease drops.",
    )
    parser.add_argument(
        "--driver",
        default=None,
        help="Kernel module to reload on hard reset. Default: auto-detected from sysfs for --iface "
        "(falling back to r8169).",
    )
    parser.add_argument("--interval", type=float, default=15, help="Seconds between checks (default: %(default)s)")
    parser.add_argument(
        "--fail-threshold",
        type=int,
        default=4,
        help="Consecutive failed checks before escalating (default: %(default)s)",
    )
    parser.add_argument(
        "--recovery-timeout",
        type=float,
        default=20,
        help="Seconds to poll for gateway reachability after a reset before escalating (default: %(default)s)",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=900,
        help="Seconds to back off after a remediation attempt before escalating again (default: %(default)s)",
    )
    return parser.parse_args(argv)


def _query_default_route(cmd: list[str]) -> str | None:
    try:
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    match = re.search(r"default via (\S+)", out)
    return match.group(1) if match else None


def detect_default_gateway(iface: str | None = None) -> str | None:
    if iface:
        gw = _query_default_route(["ip", "route", "show", "default", "dev", iface])
        if gw:
            return gw
    return _query_default_route(["ip", "route", "show", "default"])


def detect_driver(iface: str, fallback: str = "r8169") -> str:
    driver_link = f"/sys/class/net/{iface}/device/driver"
    try:
        target = os.readlink(driver_link)
    except OSError:
        return fallback
    name = os.path.basename(target.rstrip("/"))
    return name or fallback


def read_stat_counter(iface: str, counter: str) -> int | None:
    path = f"/sys/class/net/{iface}/statistics/{counter}"
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def read_tx_packets(iface: str) -> int | None:
    return read_stat_counter(iface, "tx_packets")


def read_rx_packets(iface: str) -> int | None:
    return read_stat_counter(iface, "rx_packets")


def _format_counter_delta(start: int | None, end: int | None) -> str:
    if start is None or end is None:
        return "n/a"
    return f"{start}->{end} ({end - start:+d})"


def probe_reachable(
    gateway: str,
    iface: str | None = None,
    count: int = 3,
    timeout: int = 2,
) -> bool:
    cmd = ["ping"]
    if iface:
        cmd.extend(["-I", iface])
    cmd.extend(["-c", str(count), "-W", str(timeout), gateway])
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    return result.returncode == 0


def wait_for_recovery(
    iface: str,
    fixed_gateway: str | None,
    last_gateway: str | None,
    timeout: float,
    poll_interval: float = 2.0,
) -> tuple[bool, str | None]:
    deadline = time.monotonic() + max(0.0, timeout)
    gw = fixed_gateway or last_gateway
    while not _shutdown:
        detected = fixed_gateway or detect_default_gateway(iface)
        if detected:
            gw = detected
        if gw and probe_reachable(gw, iface=iface, count=1, timeout=1):
            return True, gw
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _sleep_interruptible(min(poll_interval, remaining))
    return False, gw


def soft_reset(iface: str) -> None:
    log.warning("Attempting soft reset of %s (ip link down/up)", iface)
    subprocess.run(["ip", "link", "set", iface, "down"], check=False)
    _sleep_interruptible(2)
    subprocess.run(["ip", "link", "set", iface, "up"], check=False)
    _sleep_interruptible(1)


def hard_reset(driver: str) -> None:
    log.warning("Attempting hard reset (modprobe -r %s && modprobe %s)", driver, driver)
    subprocess.run(["modprobe", "-r", driver], check=False)
    _sleep_interruptible(2)
    subprocess.run(["modprobe", driver], check=False)
    _sleep_interruptible(1)


def remediate(
    iface: str,
    fixed_gateway: str | None,
    last_gateway: str | None,
    recovery_timeout: float = 20.0,
    explicit_driver: str | None = None,
) -> str | None:
    driver = explicit_driver or detect_driver(iface)

    t0 = time.monotonic()
    soft_reset(iface)
    recovered, gw = wait_for_recovery(iface, fixed_gateway, last_gateway, recovery_timeout)
    if recovered:
        log.warning(
            "Recovered after soft reset of %s in %.1fs (gateway=%s)",
            iface,
            time.monotonic() - t0,
            gw,
        )
        return gw

    t1 = time.monotonic()
    hard_reset(driver)
    recovered, gw = wait_for_recovery(iface, fixed_gateway, gw or last_gateway, recovery_timeout)
    if recovered:
        log.warning(
            "Recovered after hard reset of %s in %.1fs (gateway=%s)",
            driver,
            time.monotonic() - t1,
            gw,
        )
    else:
        log.error(
            "Still unreachable after soft reset (%s) and hard reset (%s); will retry after cooldown",
            iface,
            driver,
        )
    return gw


def run_check_cycle(
    args: argparse.Namespace,
    state: dict[str, int | str | None],
) -> None:
    """Execute one watchdog check iteration, mutating `state` in place."""
    if state["fail_count"] == 0:
        state["window_tx_start"] = read_tx_packets(args.iface)
        state["window_rx_start"] = read_rx_packets(args.iface)

    current_gw = args.gateway or detect_default_gateway(args.iface)
    if current_gw:
        if state["last_gateway"] != current_gw:
            log.info("Detected default gateway %s for %s", current_gw, args.iface)
        state["last_gateway"] = current_gw

    probe_gw = current_gw or state["last_gateway"]
    assert probe_gw is None or isinstance(probe_gw, str)

    reachable = bool(probe_gw) and probe_reachable(probe_gw, iface=args.iface)

    if reachable:
        fail_count = int(state["fail_count"] or 0)
        if fail_count:
            log.info(
                "Gateway %s reachable again via %s after %d failed check(s)",
                probe_gw,
                args.iface,
                fail_count,
            )
        state["fail_count"] = 0
        state["window_tx_start"] = None
        state["window_rx_start"] = None
        log.debug("Check OK: %s -> %s reachable", args.iface, probe_gw)
        _sleep_interruptible(args.interval)
        return

    fail_count = int(state["fail_count"] or 0) + 1
    state["fail_count"] = fail_count
    if probe_gw:
        log.warning(
            "Check failed (%d/%d): %s -> %s unreachable",
            fail_count,
            args.fail_threshold,
            args.iface,
            probe_gw,
        )
    else:
        log.warning(
            "Check failed (%d/%d): %s has no default gateway",
            fail_count,
            args.fail_threshold,
            args.iface,
        )

    if fail_count >= args.fail_threshold:
        tx_end = read_tx_packets(args.iface)
        rx_end = read_rx_packets(args.iface)
        tx_start = state["window_tx_start"]
        rx_start = state["window_rx_start"]
        assert tx_start is None or isinstance(tx_start, int)
        assert rx_start is None or isinstance(rx_start, int)

        log.error(
            "Gateway %s unreachable via %s for %d consecutive check(s) "
            "(tx_packets=%s, rx_packets=%s); escalating remediation.",
            probe_gw or "<none>",
            args.iface,
            fail_count,
            _format_counter_delta(tx_start, tx_end),
            _format_counter_delta(rx_start, rx_end),
        )
        new_gw = remediate(
            args.iface,
            args.gateway,
            probe_gw,
            recovery_timeout=args.recovery_timeout,
            explicit_driver=args.driver,
        )
        if new_gw:
            state["last_gateway"] = new_gw

        state["fail_count"] = 0
        state["window_tx_start"] = None
        state["window_rx_start"] = None
        log.info("Entering cooldown of %ss before further escalation", args.cooldown)
        _sleep_interruptible(args.cooldown)
        return

    _sleep_interruptible(args.interval)


def main(argv: list[str] | None = None) -> int:
    global _shutdown
    _shutdown = False

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    args = parse_args(argv)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    initial_gateway = args.gateway or detect_default_gateway(args.iface)
    log.info(
        "Starting nic-watchdog: iface=%s gateway=%s driver=%s interval=%ss "
        "fail-threshold=%d recovery-timeout=%ss cooldown=%ss",
        args.iface,
        initial_gateway or "<auto>",
        args.driver or detect_driver(args.iface),
        args.interval,
        args.fail_threshold,
        args.recovery_timeout,
        args.cooldown,
    )

    state: dict[str, int | str | None] = {
        "fail_count": 0,
        "last_gateway": initial_gateway,
        "window_tx_start": None,
        "window_rx_start": None,
    }

    while not _shutdown:
        run_check_cycle(args, state)

    log.info("Received shutdown signal, exiting")
    return 0


def _sleep_interruptible(seconds: float) -> None:
    end = time.monotonic() + seconds
    while not _shutdown and time.monotonic() < end:
        time.sleep(min(1.0, end - time.monotonic()))


if __name__ == "__main__":
    sys.exit(main())
