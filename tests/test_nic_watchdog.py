import unittest
from unittest import mock

import nic_watchdog


class NicWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        nic_watchdog._shutdown = False

    def _make_args(self, **overrides):
        defaults = [
            "--iface",
            "enp6s0",
            "--interval",
            "0",
            "--fail-threshold",
            "4",
            "--recovery-timeout",
            "4",
            "--cooldown",
            "0",
        ]
        args = nic_watchdog.parse_args(defaults)
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def _initial_state(self, last_gateway: str | None = "192.168.88.1"):
        return {
            "fail_count": 0,
            "last_gateway": last_gateway,
            "window_tx_start": None,
            "window_rx_start": None,
        }

    def test_escalates_even_when_tx_packets_advance_and_rx_is_frozen(self) -> None:
        """Regression test for the 2026-12-15 60h outage: advancing tx_packets must not skip remediation."""
        args = self._make_args(fail_threshold=4)
        state = self._initial_state("192.168.88.1")

        # tx_packets advances from 770416 to 770428 while rx_packets stays frozen at 500100
        tx_values = iter([770416, 770428])
        rx_values = iter([500100, 500100])

        with (
            mock.patch.object(nic_watchdog, "detect_default_gateway", return_value="192.168.88.1"),
            mock.patch.object(nic_watchdog, "probe_reachable", return_value=False) as mock_probe,
            mock.patch.object(nic_watchdog, "read_tx_packets", side_effect=lambda _: next(tx_values)),
            mock.patch.object(nic_watchdog, "read_rx_packets", side_effect=lambda _: next(rx_values)),
            mock.patch.object(nic_watchdog, "remediate", return_value="192.168.88.1") as mock_remediate,
            mock.patch.object(nic_watchdog, "_sleep_interruptible"),
            self.assertLogs("nic-watchdog", level="WARNING") as captured,
        ):
            for _ in range(4):
                nic_watchdog.run_check_cycle(args, state)

        self.assertEqual(mock_probe.call_count, 4)
        mock_probe.assert_called_with("192.168.88.1", iface="enp6s0")
        mock_remediate.assert_called_once_with(
            "enp6s0",
            None,
            "192.168.88.1",
            recovery_timeout=4,
            explicit_driver=None,
        )
        self.assertEqual(state["fail_count"], 0)
        joined_logs = "\n".join(captured.output)
        self.assertIn("tx_packets=770416->770428 (+12)", joined_logs)
        self.assertIn("rx_packets=500100->500100 (+0)", joined_logs)

    def test_escalates_even_when_both_tx_and_rx_advance(self) -> None:
        """Broadcast RX traffic on the LAN while TX is silently wedged must still trigger remediation."""
        args = self._make_args(fail_threshold=2)
        state = self._initial_state("192.168.88.1")

        tx_values = iter([100, 106])
        rx_values = iter([200, 215])

        with (
            mock.patch.object(nic_watchdog, "detect_default_gateway", return_value="192.168.88.1"),
            mock.patch.object(nic_watchdog, "probe_reachable", return_value=False),
            mock.patch.object(nic_watchdog, "read_tx_packets", side_effect=lambda _: next(tx_values)),
            mock.patch.object(nic_watchdog, "read_rx_packets", side_effect=lambda _: next(rx_values)),
            mock.patch.object(nic_watchdog, "remediate", return_value="192.168.88.1") as mock_remediate,
            mock.patch.object(nic_watchdog, "_sleep_interruptible"),
        ):
            nic_watchdog.run_check_cycle(args, state)
            nic_watchdog.run_check_cycle(args, state)

        mock_remediate.assert_called_once()

    def test_boot_without_default_route_does_not_exit_and_remediates(self) -> None:
        """If NIC wedges at boot before DHCP succeeds, missing default gateway counts as failure and resets NIC."""
        args = self._make_args(fail_threshold=2)
        state = self._initial_state(last_gateway=None)

        with (
            mock.patch.object(nic_watchdog, "detect_default_gateway", return_value=None),
            mock.patch.object(nic_watchdog, "probe_reachable") as mock_probe,
            mock.patch.object(nic_watchdog, "read_tx_packets", return_value=0),
            mock.patch.object(nic_watchdog, "read_rx_packets", return_value=0),
            mock.patch.object(nic_watchdog, "remediate", return_value="192.168.88.1") as mock_remediate,
            mock.patch.object(nic_watchdog, "_sleep_interruptible"),
        ):
            nic_watchdog.run_check_cycle(args, state)
            self.assertEqual(state["fail_count"], 1)
            nic_watchdog.run_check_cycle(args, state)

        mock_probe.assert_not_called()
        mock_remediate.assert_called_once_with(
            "enp6s0",
            None,
            None,
            recovery_timeout=4,
            explicit_driver=None,
        )
        self.assertEqual(state["last_gateway"], "192.168.88.1")

    def test_uses_cached_gateway_when_dhcp_lease_drops(self) -> None:
        """When DHCP expires mid-run and removes the default route, cached gateway is still probed."""
        args = self._make_args(fail_threshold=4)
        state = self._initial_state(last_gateway="192.168.88.1")

        with (
            mock.patch.object(nic_watchdog, "detect_default_gateway", return_value=None),
            mock.patch.object(nic_watchdog, "probe_reachable", return_value=False) as mock_probe,
            mock.patch.object(nic_watchdog, "read_tx_packets", return_value=10),
            mock.patch.object(nic_watchdog, "read_rx_packets", return_value=10),
            mock.patch.object(nic_watchdog, "_sleep_interruptible"),
        ):
            nic_watchdog.run_check_cycle(args, state)

        mock_probe.assert_called_once_with("192.168.88.1", iface="enp6s0")
        self.assertEqual(state["fail_count"], 1)

    def test_remediate_polls_dhcp_recovery_before_hard_reset(self) -> None:
        """Soft reset waits for delayed DHCP recovery instead of immediately firing hard_reset."""
        # Simulate DHCP taking 2 poll attempts after soft_reset before gateway responds
        probe_results = iter([False, False, True])

        with (
            mock.patch.object(nic_watchdog, "detect_driver", return_value="r8169"),
            mock.patch.object(nic_watchdog, "soft_reset") as mock_soft,
            mock.patch.object(nic_watchdog, "hard_reset") as mock_hard,
            mock.patch.object(
                nic_watchdog,
                "detect_default_gateway",
                side_effect=[None, None, "192.168.88.1"],
            ),
            mock.patch.object(
                nic_watchdog,
                "probe_reachable",
                side_effect=lambda *a, **kw: next(probe_results),
            ),
            mock.patch.object(nic_watchdog, "_sleep_interruptible"),
        ):
            gw = nic_watchdog.remediate(
                "enp6s0",
                fixed_gateway=None,
                last_gateway="192.168.88.1",
                recovery_timeout=10.0,
            )

        mock_soft.assert_called_once_with("enp6s0")
        mock_hard.assert_not_called()
        self.assertEqual(gw, "192.168.88.1")

    def test_remediate_escalates_to_hard_reset_with_detected_driver(self) -> None:
        """If soft reset times out, hard_reset reloads the sysfs-detected driver."""
        clock = [0.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            clock[0] += seconds

        # Soft reset times out (2 probes fail across 2s timeout), then hard reset succeeds on 2nd poll
        def fake_probe(gw: str, iface: str | None = None, count: int = 1, timeout: int = 1) -> bool:
            return mock_hard.called

        with (
            mock.patch.object(nic_watchdog, "detect_driver", return_value="r8169"),
            mock.patch.object(nic_watchdog, "soft_reset") as mock_soft,
            mock.patch.object(nic_watchdog, "hard_reset") as mock_hard,
            mock.patch.object(nic_watchdog, "detect_default_gateway", return_value="192.168.88.1"),
            mock.patch.object(nic_watchdog, "probe_reachable", side_effect=fake_probe),
            mock.patch.object(nic_watchdog.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(nic_watchdog, "_sleep_interruptible", side_effect=fake_sleep),
        ):
            gw = nic_watchdog.remediate(
                "enp6s0",
                fixed_gateway=None,
                last_gateway="192.168.88.1",
                recovery_timeout=2.0,
            )

        mock_soft.assert_called_once_with("enp6s0")
        mock_hard.assert_called_once_with("r8169")
        self.assertEqual(gw, "192.168.88.1")

    def test_detect_driver_reads_sysfs_symlink(self) -> None:
        with mock.patch("os.readlink", return_value="../../../../bus/pci/drivers/e1000e"):
            self.assertEqual(nic_watchdog.detect_driver("eth0"), "e1000e")

        with mock.patch("os.readlink", side_effect=OSError("missing")):
            self.assertEqual(nic_watchdog.detect_driver("eth0"), "r8169")

    def test_probe_reachable_binds_interface(self) -> None:
        completed = subprocess_result = mock.Mock(returncode=0)
        with mock.patch("subprocess.run", return_value=subprocess_result) as mock_run:
            ok = nic_watchdog.probe_reachable("192.168.88.1", iface="enp6s0", count=3, timeout=2)
        self.assertTrue(ok)
        mock_run.assert_called_once_with(
            ["ping", "-I", "enp6s0", "-c", "3", "-W", "2", "192.168.88.1"],
            stdout=nic_watchdog.subprocess.DEVNULL,
            stderr=nic_watchdog.subprocess.DEVNULL,
        )


if __name__ == "__main__":
    unittest.main()
