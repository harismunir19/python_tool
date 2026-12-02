import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ui.swd_integration import (
    DEVICE_PROFILE_PATH,
    HardwareMonitorWorker,
)


class TestHardwareMonitorWorker(unittest.TestCase):
    def test_emits_first_sample_and_only_marks_pin_changes(self):
        samples = []
        identity_a = SimpleNamespace(
            hardware_id=3,
            pin_states=(1, 1, 0, 0),
        )
        identity_b = SimpleNamespace(
            hardware_id=7,
            pin_states=(1, 1, 1, 0),
        )
        service = MagicMock()
        service.identify.side_effect = (identity_a, identity_a, identity_b)
        worker = HardwareMonitorWorker(
            "programmer.exe",
            "STLINK123",
            DEVICE_PROFILE_PATH,
            interval_seconds=0,
        )

        def stop_after_three_samples(identity, changed):
            samples.append((identity, changed))
            if len(samples) == 3:
                worker.request_stop()

        worker.sampled.connect(stop_after_three_samples)

        with patch("ui.swd_integration.STLinkMemoryBackend"):
            with patch(
                "ui.swd_integration.HardwareIdentificationService",
                return_value=service,
            ):
                worker.run()

        self.assertEqual(
            [(identity.hardware_id, changed) for identity, changed in samples],
            [(3, True), (3, False), (7, True)],
        )
        self.assertEqual(service.identify.call_count, 3)

    def test_stop_request_prevents_another_sample(self):
        identity = SimpleNamespace(
            hardware_id=3,
            pin_states=(1, 1, 0, 0),
        )
        service = MagicMock()
        service.identify.return_value = identity
        worker = HardwareMonitorWorker(
            "programmer.exe",
            "STLINK123",
            DEVICE_PROFILE_PATH,
            interval_seconds=1,
        )
        samples = []

        def stop_after_first_sample(sample, changed):
            samples.append((sample, changed))
            worker.request_stop()

        worker.sampled.connect(stop_after_first_sample)

        with patch("ui.swd_integration.STLinkMemoryBackend"):
            with patch(
                "ui.swd_integration.HardwareIdentificationService",
                return_value=service,
            ):
                worker.run()

        self.assertEqual(samples, [(identity, True)])
        self.assertEqual(service.identify.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
