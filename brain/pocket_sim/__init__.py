"""Device simulator: the device half of the protocol in pure Python, plus
renderers and audio feeding (later milestones)."""

from .device_model import DeviceModel, FakeClock

__all__ = ["DeviceModel", "FakeClock"]
