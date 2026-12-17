"""
device_manager.py

Handles functionality of device and monitors for devices
When it finds a new device, it creates a new device object and updates the device list
and that devices settings
When it sees a missing device, it removes that device ojbect from the device list
Manages a devices streaming state as well as changes to device name
Manages the leader follower connections
"""

import asyncio
import logging
import traceback
from types import CoroutineType
from typing import Any, cast

import event_emitter as events
import socketio

from backend_py.src.models import (
    DeviceModel,
    DeviceType,
    ManagedEvent,
    StreamEncodeTypeEnum,
    StreamInfoModel,
    StreamTypeEnum,
)
from backend_py.src.services.recordings.recordings_service import RecordingsService

from ..preferences import SettingsManager
from .device_utils import find_device_with_bus_info, is_process_alive, list_diff
from .drivers.device import Device, DeviceInfo
from .drivers.ehd import EHDDevice
from .drivers.registry import lookup_vid_pid
from .drivers.shd import SHDDevice
from .drivers.video4linux.enumeration import list_devices
from .exceptions import DeviceNotFoundException
from .pwm.serial_pwm_controller import SerialPWMController


def todict(obj, classkey=None) -> Any:
    if isinstance(obj, dict):
        data = {}
        for k, v in obj.items():
            data[k] = todict(v, classkey)
        return data
    elif hasattr(obj, "_ast"):
        return todict(obj._ast())
    elif hasattr(obj, "__iter__") and not isinstance(obj, str):
        return [todict(v, classkey) for v in obj]
    elif hasattr(obj, "__dict__"):
        data = dict(
            [
                (key, todict(value, classkey))
                for key, value in obj.__dict__.items()
                if not callable(value) and not key.startswith("_")
            ]
        )
        if classkey is not None and hasattr(obj, "__class__"):
            data[classkey] = obj.__class__.__name__
        return data
    else:
        return obj


class DeviceManager(events.EventEmitter):
    """
    Class for interfacing with and monitoring devices
    """

    # Recordings are stopped (and cannot be started) below this much free space
    MIN_RECORDING_FREE_BYTES = 2 * 1024**3

    def __init__(
        self,
        sio: socketio.AsyncServer,
        settings_manager: SettingsManager,
        serial: SerialPWMController,
        recordings_service: RecordingsService,
    ) -> None:
        super().__init__()

        self.device_dict: dict[str, Device] = {}

        self.sio = sio
        self.settings_manager = settings_manager
        self._is_monitoring = False
        # List of devices with stream errors
        self.stream_errors: list[str] = []

        self.recordings_service = recordings_service

        self.serial = serial

        self.logger = logging.getLogger("dwe_os_2.cameras.DeviceManager")

        # Captured in start_monitoring
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def devices(self) -> list[Device]:
        return list(self.device_dict.values())

    def start_monitoring(self) -> None:
        """
        Begin monitoring for devices in the background
        """
        self._is_monitoring = True
        self._loop = asyncio.get_running_loop()
        asyncio.create_task(self._monitor())
        asyncio.create_task(self._monitor_disk_usage())

    def stop_monitoring(self) -> None:
        """
        Stop monitoring for devices
        """
        self._is_monitoring = False

        for device in self.devices:
            device.stream_runner.stop()
            device.close()

        if self.serial:
            self.serial.close()

    def create_device(self, device_info: DeviceInfo) -> Device | None:
        """
        Create a new device based on enumerated device info
        """
        device_metadata = lookup_vid_pid(device_info.vid, device_info.pid)

        if not device_metadata:
            return None

        match device_metadata.device_type:
            case DeviceType.EXPLOREHD:
                device = EHDDevice(device_info, device_metadata)
            case DeviceType.STELLARHD_LEADER:
                device = SHDDevice(device_info, device_metadata)
            case DeviceType.STELLARHD_FOLLOWER:
                device = SHDDevice(device_info, device_metadata)
            case _:
                # Not a DWE device
                return None

        # we need to broadcast that there was a stream error so that the frontend knows
        # there may be a kernel issue
        device.stream_runner.on(
            "stream_error",
            lambda _: self._append_stream_error(device),
        )

        # Hack to allow shd to save follower and leader settings on removal
        device.on("save", lambda: self.settings_manager.save_device(device))

        device.on(
            "updated", lambda: self._schedule_async(self.sio.emit("device_updated"))
        )

        device.on(
            "frame_stats", lambda: self._schedule_async(self._emit_frame_stats(device))
        )

        # Only followers will update PWM frequency
        if self.serial and device.can_follow:
            device.on("pwm_frequency", self.serial.apply_from_fps)

        return device

    def _append_stream_error(self, device: Device) -> None:
        """
        Helper function to append a gst error
        """
        device.stream.enabled = False
        self.stream_errors.append(device.bus_info)

    def _sort_devices(self) -> None:
        self.device_dict = dict(
            sorted(
                self.device_dict.items(),
                key=lambda item: (item[1].device_type.value, item[0]),
            )
        )

    def get_devices(self) -> list[DeviceModel]:
        """
        Compile and sort a list of devices for jsonifcation
        """
        device_list = [DeviceModel.model_validate(device) for device in self.devices]
        return device_list

    def set_device_option(
        self, bus_info: str, option: str, option_value: int | bool
    ) -> bool:
        """
        Set a device option
        """
        try:
            device = self._find_device_with_bus_info(bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {bus_info}")
            return False

        device.set_option(option, option_value)

        self.settings_manager.save_device(device)
        return True

    def configure_device_stream(self, stream_info: StreamInfoModel) -> bool:
        """
        Configure a device's stream with the given stream info
        """
        try:
            device = self._find_device_with_bus_info(stream_info.bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {stream_info.bus_info}")
            return False

        self.logger.info("Configuring stream")

        stream_format = stream_info.stream_format
        width: int = stream_format.width
        height: int = stream_format.height
        interval = stream_format.interval
        encode_type: StreamEncodeTypeEnum = stream_info.encode_type
        stream_type: StreamTypeEnum = stream_info.stream_type
        endpoints = stream_info.endpoints

        # For DWVO streams only:
        # Endpoints are read live while recording, so changing only them must not
        # restart the stream and split the recording into a new file
        only_endpoints_changed = (
            device.stream_runner.started
            and device.stream.stream_type == StreamTypeEnum.RECORDING
            and stream_type == StreamTypeEnum.RECORDING
            and device.stream.encode_type == encode_type
            and device.stream.width == width
            and device.stream.height == height
            and device.stream.interval == interval
        )

        device.configure_stream(
            encode_type, width, height, interval, stream_type, endpoints
        )

        should_start = stream_info.enabled
        if (
            should_start
            and stream_type == StreamTypeEnum.RECORDING
            and not self._can_record()
        ):
            self.logger.error(
                "Cannot start recording with less than "
                f"{int(self.MIN_RECORDING_FREE_BYTES / (1024**3))} "
                "GB of disk space remaining"
            )
            should_start = False
            # The frontend assumes the stream started, so make it refetch
            device.emit("updated")

        if should_start:
            # We don't restart the stream if it's a dwvo stream that is also recording
            # and only changed its endpoints
            if not only_endpoints_changed:
                device.start_stream()
        else:
            device.stop_stream()

        self.settings_manager.save_device(device)
        return should_start == stream_info.enabled

    def set_device_nickname(self, bus_info: str, nickname: str) -> bool:
        """
        Set a device nickname
        """
        try:
            device = self._find_device_with_bus_info(bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {bus_info}")
            return False

        self.logger.info(f"Setting nickname of {bus_info} to {nickname}")

        device.set_nickname(nickname)

        self.settings_manager.save_device(device)
        return True

    def set_device_uvc_control(
        self, bus_info: str, control_id: int, control_value: int | float
    ) -> bool:
        """
        Set a device UVC control
        """
        try:
            device = self._find_device_with_bus_info(bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {bus_info}")
            return False

        device.set_pu(control_id, control_value)

        self.settings_manager.save_device(device)
        return True

    def add_follower(
        self, leader_bus_info: str, follower_bus_info: str, external=False
    ) -> bool:
        """
        Add a follower to a leader
        """
        try:
            leader_device = self._find_device_with_bus_info(leader_bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {leader_bus_info}")
            return False
        try:
            follower_device = self._find_device_with_bus_info(follower_bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {follower_bus_info}")
            return False

        if follower_device.device_type != DeviceType.STELLARHD_FOLLOWER:
            self.logger.warning("Attempted to add follower of non-follower type")
            return False

        leader_device = cast(SHDDevice, leader_device)
        follower_device = cast(SHDDevice, follower_device)
        if not leader_device.add_follower(follower_device, external=external):
            return False

        self.settings_manager.save_device(leader_device)
        self.settings_manager.save_device(follower_device)

        return True

    def remove_follower(self, leader_bus_info: str, follower_bus_info: str) -> bool:
        """
        Remove a follower from a leader
        """
        try:
            leader_device = self._find_device_with_bus_info(leader_bus_info)
        except DeviceNotFoundException:
            self.logger.error(f"Could not find device: {leader_bus_info}")
            return False

        # FIXME: might cause error if out of date frontend
        leader_device = cast(SHDDevice, leader_device)
        try:
            follower_device = self._find_device_with_bus_info(follower_bus_info)
        except DeviceNotFoundException:
            self.logger.warning(f"Could not find device: {follower_bus_info}")
            leader_device.remove_manual(follower_bus_info)
            return True

        if follower_device.device_type != DeviceType.STELLARHD_FOLLOWER:
            self.logger.warning("Attempted to remove follower of non-follower type")
            return False

        follower_device = cast(SHDDevice, follower_device)
        leader_device.remove_follower(follower_device)

        self.settings_manager.save_device(leader_device)
        self.settings_manager.save_device(follower_device)

        return True

    def external_notify(
        self, bus_info: str, event: ManagedEvent, pid: int | None = None
    ) -> bool:
        # Implementation notes on this function:
        #
        # DEVICE_MANAGED: When a notification that a device is managed is received
        # it will stop it's stream and emit a save and update event.
        # The update event triggers a complete refetch and UI rerender
        # (something that will be worked on)
        #
        # STREAM_START: When a notification that a device is now streaming is received,
        # it will do nothing, unless it's a stellarHD. In this case it will reapply
        # sensor configurations.
        #
        # DEVICE_UNMANAGED: When a device is unmanaged, it simply flips the flag,
        # and emits a state update to rerender the UI
        #
        # If a pid is given with DEVICE_MANAGED, the monitor loop will unmanage the
        # device once that process exits, in case it never sends DEVICE_UNMANAGED

        try:
            device = self._find_device_with_bus_info(bus_info)
        except DeviceNotFoundException as e:
            self.logger.error(e)
            return False

        match event:
            case ManagedEvent.DEVICE_MANAGED:
                self.logger.info(
                    f"Setting device: {bus_info} to externally managed (pid: {pid})"
                )
                device.on_external_managed(pid)
            case ManagedEvent.STREAM_START:
                self.logger.info(
                    f"Device: {bus_info} is now streaming from another program"
                )
                device.on_external_stream_started()
            case ManagedEvent.DEVICE_UNMANAGED:
                self.logger.info(
                    f"Device: {bus_info} is no longer streaming from another program"
                )
                device.on_external_unmanaged()

        return True

    def _release_orphaned_devices(self) -> None:
        """
        Unmanage externally managed devices whose managing process has exited
        """
        for device in self.devices:
            pid = device.external_owner_pid
            if pid is None or is_process_alive(pid):
                continue

            self.logger.warning(
                f"Process {pid} managing device: {device.bus_info} exited without "
                "unmanaging it"
            )
            device.on_external_unmanaged()

    def _find_device_with_bus_info(self, bus_info: str) -> Device:
        """
        Utility to find a device with bus info
        """
        device = find_device_with_bus_info(self.device_dict, bus_info)
        if not device:
            raise DeviceNotFoundException(bus_info)
        return device

    async def _get_devices(
        self, old_devices: list[DeviceInfo], is_initial: bool = False
    ) -> list[DeviceInfo]:
        # enumerate the devices
        devices_info = list_devices()

        # find the new devices
        new_devices = list_diff(devices_info, old_devices)

        # find the removed devices
        removed_devices: list[DeviceInfo] = list_diff(old_devices, devices_info)

        device_added = False

        while len(self.stream_errors) > 0:
            bus_info = self.stream_errors.pop()
            await self._emit_stream_error(bus_info, "Stream Error")

        # remove the old devices
        for device_info in removed_devices:
            removed_device = find_device_with_bus_info(
                self.device_dict, device_info.bus_info
            )

            if not removed_device:
                continue

            removed_device.close()

            # What to do when a device is unplugged
            # Remove unplugged followers from leaders, and unplugged leaders
            # as leaders

            removed_device.remove_device()

            self.device_dict.pop(removed_device.bus_info)
            self.logger.info(f"Device Removed: {device_info.bus_info}")

            await self.sio.emit("device_removed", device_info.bus_info)

        # add the new devices
        for device_info in new_devices:
            try:
                device = self.create_device(device_info)
                if not device:
                    continue
            except Exception as e:
                traceback.print_exc()
                devices_info.remove(device_info)
                self.logger.warning(e)
                continue
            # append the device to the device list
            self.device_dict[device.bus_info] = device
            # load the settings
            self.settings_manager.load_device(device, self.device_dict)

            # Output device to log (after loading settings)
            self.logger.info(f"Device Added: {device_info.bus_info}")

            device_added = True

        if len(removed_devices) > 0 or len(new_devices) > 0:
            # make sure to load the leader followers in case there are new ones to check
            self.settings_manager.link_followers(self.device_dict)
            self._sort_devices()

        if device_added:
            # FIXME: Issue where sometimes frontend updates too quickly before the
            # changes have been made
            await self.sio.emit("device_added")

        return devices_info

    def _schedule_async(self, coro: CoroutineType) -> None:
        """
        Schedule a frame_stats emit from any thread onto the main asyncio loop.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            return

    async def _emit_frame_stats(self, device: Device) -> None:
        """
        Emit frame stats to the frontend via SocketIO
        """
        # Snapshot under the lock so we don't race with the capture thread's
        # increment or with start_stream's reset.
        # NOTE: This may cause minor perf issues when dropping a lot of frames
        with device._frame_stats_lock:
            frame_stats_payload = device.frame_stats.model_dump()

        # TODO: switch more to use namespace
        await self.sio.emit(
            "device.frame_stats",
            {
                "bus_info": device.bus_info,
                "frame_stats": frame_stats_payload,
            },
        )

    async def _monitor(self) -> None:
        """
        Internal code to monitor devices for changes
        """
        devices_info: list[DeviceInfo] = []
        is_initial = True

        while self._is_monitoring:
            try:
                # get the list of devices and update the internal array
                devices_info = await self._get_devices(devices_info, is_initial)
                is_initial = False
                self._release_orphaned_devices()
            except Exception:
                # This task is the only thing that discovers devices: if it dies,
                # no device is ever added or removed again. Log and keep going.
                self.logger.exception("Device monitor pass failed")
                # Resync with the devices actually added before the failure, so the
                # next pass neither re-creates them nor misses them
                devices_info = [device.device_info for device in self.devices]

            # do not overload the bus
            await asyncio.sleep(1)

    def _can_record(self) -> bool:
        """
        Check if there is enough free disk space to record
        """
        free = self.recordings_service.get_disk_stats().free
        return free > self.MIN_RECORDING_FREE_BYTES

    async def _monitor_disk_usage(self) -> None:
        """
        Internal code to stop recordings when the disk is almost full
        """
        while self._is_monitoring:
            await asyncio.sleep(5)

            recording_devices = [
                device
                for device in self.devices
                if device.stream.enabled
                and device.stream.stream_type == StreamTypeEnum.RECORDING
            ]

            if not recording_devices or self._can_record():
                continue

            # Logged as an error so the frontend shows it as a toast
            self.logger.error(
                "Less than 2 GB of disk space remaining, stopping all recordings"
            )

            for device in recording_devices:
                device.stop_stream()
                # Save so the recording does not resume on restart
                self.settings_manager.save_device(device)

            await self.sio.emit("device_updated")

    async def _emit_stream_error(self, device: str, errors: list | str) -> None:
        """
        Emit a stream_error and make sure it is not due to the device being unplugged
        """
        devices_info = list_devices()

        for dev_info in devices_info:
            if device == dev_info.bus_info:
                await self.sio.emit(
                    "stream_error", {"errors": errors, "bus_info": device}
                )
                return

        self.logger.debug("stream_error ignored due to device unplugged")
