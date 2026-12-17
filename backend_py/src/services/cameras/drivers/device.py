"""
device.py

Base class for camera device management
Handles v4l2 device finding, uvc controls, stream configuration,
and device settings management
"""

import contextlib
import errno
import logging
import threading
from typing import Any

import event_emitter as events
from linuxpy.ioctl import ioctl
from linuxpy.video import device

from backend_py.src.models import (
    ControlFlagsModel,
    ControlModel,
    ControlTypeEnum,
    FrameDropStats,
    IntervalModel,
    MenuItemModel,
    SavedDeviceModel,
    StreamEncodeTypeEnum,
    StreamEndpointModel,
    StreamTypeEnum,
    V4LControlTypeEnum,
)

from ..stream_runner import Stream, StreamRunner
from ..stream_utils import string_to_stream_encode_type
from .asic_interface import ASICInterface
from .options import BaseOption
from .registry import DeviceMetadata
from .video4linux import Camera
from .video4linux.enumeration import DeviceInfo


class Device(events.EventEmitter):
    def __init__(
        self, device_info: DeviceInfo, device_metadata: DeviceMetadata
    ) -> None:
        super().__init__()

        self.cameras: list[Camera] = []
        for device_path in device_info.device_paths:
            self.cameras.append(Camera(device_path))

        self.logger = logging.getLogger(
            f"dwe_os_2.cameras.Device.{device_info.bus_info}"
        )
        self.logger.setLevel(logging.DEBUG)

        # If this device has been constructed, we can assume the DeviceManager did
        # its job of only creating it if it's compatible.
        self.device_info = device_info
        self.vid = device_info.vid
        self.pid = device_info.pid
        self.bus_info = device_info.bus_info
        self.nickname = ""
        self.is_externally_managed = False
        # PID of the external process managing this device, if it reported one
        self.external_owner_pid: int | None = None
        self.stream = Stream(bus_info=self.bus_info)

        # ASIC Interface for low level register read/writes
        self.asic_interface = ASICInterface(self.cameras[0])
        self.string3 = self.asic_interface.read_string3()

        # Thread safety
        self._configuration_lock = threading.Lock()

        # Grab the device metadata
        self.manufacturer = device_metadata.manufacturer
        self.name = device_metadata.name
        self.device_type = device_metadata.device_type

        # frame stats is touched by both the main thread and the capture thread
        self._frame_stats_lock = threading.Lock()
        self.frame_stats = FrameDropStats(num_drops=0)

        # each device has a streamrunner, but not all of them are used if
        # they are a follower (shd)
        self.stream_runner = StreamRunner(self.stream)
        self.stream_runner.on("frame_drop", self._update_drop_stats)

        for camera in self.cameras:
            for encoding in camera.formats:
                encode_type = string_to_stream_encode_type(encoding)
                if encode_type != StreamEncodeTypeEnum.NONE:
                    self.stream.encode_type = encode_type
                    # The highest resolution is the default
                    # Most users will use this, however it is available to be changed
                    # in the frontend
                    self.stream.width = camera.formats[encoding][0].width
                    self.stream.height = camera.formats[encoding][0].height
                    self.stream.interval.denominator = (
                        camera.formats[encoding][0].intervals[0].denominator
                    )
                    self.stream.interval.numerator = (
                        camera.formats[encoding][0].intervals[0].numerator
                    )
                    break

        self.v4l2_device = device.Device(self.cameras[0].path)  # for control purposes
        self.v4l2_device.open()

        # This must be configured by the implementing class
        self._options: dict[str, BaseOption] = {}

        # list the controls and store them
        self.controls = []

        self._id_counter = 1

        self._get_controls()

    @property
    def can_lead(self) -> bool:
        return False

    @property
    def can_follow(self) -> bool:
        return False

    def on_external_stream_started(self) -> None:
        pass

    def on_external_unmanaged(self) -> None:
        self.is_externally_managed = False
        self.external_owner_pid = None
        self.emit("updated")  # Trigger UI update

    def on_external_managed(self, owner_pid: int | None = None) -> None:
        self.is_externally_managed = True
        self.external_owner_pid = owner_pid
        self.stop_stream()
        # Save the fact that the stream is stopped (could be done from updated)
        self.emit("save")
        self.emit("updated")  # Trigger UI update

    def _update_drop_stats(self) -> None:
        with self._frame_stats_lock:
            self.frame_stats.num_drops += 1
        self.emit("frame_stats")

    def _on_stream_error(self, err: str) -> None:
        self.logger.error(err)
        # TODO

    def _get_options(self) -> dict[str, BaseOption]:
        return {}

    def _get_controls(self) -> None:
        self.controls: list[ControlModel] = []

        if not self.v4l2_device.controls:
            # TODO: If this happens, should delete the device, instead of just
            # potentially dying (will never happen anyway)
            self.logger.error(
                "v4l2_device.controls == None. Unable to get controls. "
                "This might be fatal."
            )
            return

        for ctrl in self.v4l2_device.controls.values():
            internal_enum = V4LControlTypeEnum(ctrl.type)
            control_type = ControlTypeEnum(internal_enum.name)

            # FIXME: Should not suppress, should instead log this and use it

            with contextlib.suppress(BaseException):
                max_value = ctrl.maximum

            with contextlib.suppress(BaseException):
                min_value = ctrl.minimum

            with contextlib.suppress(BaseException):
                step = ctrl.step

            # Can we access the default_value without using the private variable?
            default_value = ctrl._info.default_value

            menu: list[MenuItemModel] = []
            match control_type:
                case ControlTypeEnum.MENU:
                    for i in ctrl.data:
                        menu_item = ctrl.data[i]
                        menu.append(MenuItemModel(index=i, name=menu_item))

            flags = ControlFlagsModel(
                default_value=default_value,
                max_value=max_value,
                min_value=min_value,
                step=step,
                control_type=control_type,
                menu=menu,
            )
            control = ControlModel(
                control_id=ctrl.id, name=ctrl.name, value=ctrl.value, flags=flags
            )

            self.controls.append(control)

    def find_camera_with_format(self, fmt: str) -> Camera | None:
        for cam in self.cameras:
            if cam.has_format(fmt):
                return cam
        return None

    def set_nickname(self, nickname: str) -> None:
        with self._configuration_lock:
            self.nickname = nickname

    def configure_stream(
        self,
        encode_type: StreamEncodeTypeEnum,
        width: int,
        height: int,
        interval: IntervalModel,
        stream_type: StreamTypeEnum,
        stream_endpoints: list[StreamEndpointModel] | None = None,
    ) -> None:
        if stream_endpoints is None:
            stream_endpoints = []

        camera: Camera | None = None
        match encode_type:
            # I know this looks scuffed, but we can't use the stream encode type,
            # because it does not directly map to the format
            # A utility function is not really useful
            case StreamEncodeTypeEnum.H264:
                camera = self.find_camera_with_format("H264")
            case StreamEncodeTypeEnum.MJPG:
                camera = self.find_camera_with_format("MJPG")
            case StreamEncodeTypeEnum.SOFTWARE_H264:
                camera = self.find_camera_with_format("MJPG")
            case _:
                pass
        if not camera:
            self.logger.warning(
                "Attempting to select incompatible encoding type. "
                "This is undefined behavior."
            )
            return

        with self._configuration_lock:
            self.stream.device_path = camera.path
            self.stream.width = width
            self.stream.height = height
            self.stream.interval = interval
            self.stream.endpoints = stream_endpoints
            self.stream.encode_type = encode_type
            self.stream.stream_type = stream_type

            # Update the pwm frequency with the new fps
            # TODO: This should be on a command bus or something, not emitted from
            # the device like this
            self.emit("pwm_frequency", self.stream.interval.denominator)

    def add_controls_from_options(self, options: dict[str, BaseOption]) -> None:
        self._options = options
        for option_name in options:
            option = options[option_name]
            value = option.get_value()
            self.controls.insert(
                0,
                ControlModel(
                    control_id=-self._id_counter,
                    name=option.name,
                    value=value,
                    flags=option.control_flags,
                ),
            )
            self._id_counter += 1

    def start_stream(self) -> None:
        if self.is_externally_managed:
            self.logger.info("Cannot start the stream of an externally managed device")
            return

        with self._frame_stats_lock:
            self.frame_stats = FrameDropStats(num_drops=0)

        with self._configuration_lock:
            self.stream.enabled = True
            self.stream_runner.start()

        # FIXME: What is a better way to do this? An event bus could work,
        # especially since we are propagating this 3 levels up
        # For example: self.event_bus.emit("stream_started", self)
        self.emit("frame_stats")

    def stop_stream(self) -> None:
        with self._configuration_lock:
            self.stream.enabled = False
            self.stream_runner.stop()

    def close(self) -> None:
        """
        Cleanup resources of the device
        """
        self.stream_runner.stop()
        for camera in self.cameras:
            camera.close()
        self.v4l2_device.close()

        self.asic_interface.stop()

    def load_settings(self, saved_device: SavedDeviceModel) -> None:
        self.logger.info("Loading device settings")

        # A manual control is inactive while its auto mode is on (e.g. White Balance
        # Temperature with auto white balance), and the camera refuses writes to it.
        # The saved value is only a reading of what the auto mode chose, so skip it.
        skipped = []
        for control in saved_device.controls:
            if self._is_control_inactive(control.control_id):
                self.logger.debug(f"Control inactive: {control.name}")
                skipped.append(control)
                continue
            self.set_pu(control.control_id, control.value)

        # Saved controls are in ID order, which does not always put an auto mode
        # before the manual control it locks (Focus, Automatic has a higher ID than
        # Focus, Absolute). Now that the auto modes are restored, retry the skipped.
        for control in skipped:
            if self._is_control_inactive(control.control_id):
                self.logger.debug(f"Not restoring {control.name}: control is inactive")
                continue
            self.set_pu(control.control_id, control.value)

        self.configure_stream(
            saved_device.stream.encode_type,
            saved_device.stream.width,
            saved_device.stream.height,
            saved_device.stream.interval,
            saved_device.stream.stream_type,
            saved_device.stream.endpoints,
        )

        with self._configuration_lock:
            self.stream.enabled = saved_device.stream.enabled
            self.nickname = saved_device.nickname

    def unconfigure_stream(self) -> None:
        self.stream_runner.stop()
        self.logger.info(self._fmt_log("Stream stopped"))

    def _is_control_inactive(self, control_id: int) -> bool:
        """
        Whether a V4L2 control is inactive right now, so the camera refuses writes.

        linuxpy reads the control flags once, when the device is opened, so they become
        stale when an auto mode changes. Here, we ask the driver for the live flags.

        (Similar to how we planned to handle this before we scrapped it)
        """
        if control_id < 0:
            return False  # DWE control, not a V4L2 one

        query = device.raw.v4l2_query_ext_ctrl()
        query.id = control_id
        try:
            ioctl(self.v4l2_device, device.IOC.QUERY_EXT_CTRL, query)
        except OSError:
            # Unknown control: let set_pu report it later
            # Technically unideal but should be sufficient
            return False
        return bool(query.flags & device.ControlFlag.INACTIVE)

    def get_pu(self, control_id: int) -> int | None:
        if not self.v4l2_device.controls:
            # This should never happen, because if the controls were not accessible,
            #  the device would not have been initialized properly,
            #  but we check just in case
            self.logger.error("v4l2_device.controls == None. Unable to get pu")
            return None
        control = self.v4l2_device.controls[control_id]
        return control.value

    def set_pu(
        self, control_id: int, value: int | float | bool, from_save=False
    ) -> bool | None:
        if not self.v4l2_device.controls:
            self.logger.critical("v4l2_device.controls is None; unable to run set_pu")
            return

        # FIXME:
        # Take the thread safety ASICControls and implement that logic here instead
        # This is NOT thread safe

        if control_id < 0:
            # DWE control
            # FIXME: CRITICAL: This is very bad performance. It MUST be a dict
            for control in self.controls:
                if control.control_id == control_id:
                    control.value = value
                    for option_name in self._options:
                        if self._options[option_name].name == control.name:
                            try:
                                self.set_option(option_name, value, from_save)
                                # self.logger.info(
                                #     f"Setting {control.name} to {control.value}"
                                # )
                            except TypeError as e:
                                # TODO: return this to caller (API)
                                self.logger.info(
                                    "Encountered error setting control: "
                                    f"{control.name} - {e}"
                                )
                                return False
                            return True
            return False  # in case the id does not exist in controls

        control = self.v4l2_device.controls.get(control_id)
        if control is None:
            # e.g. a saved control that this camera (or its firmware) does not have
            self.logger.warning(f"Unknown control id {control_id}; not setting it")
            return False

        try:
            control.value = value
        except AttributeError as e:
            # Usually happens when the parameter can no longer be written to (disabled)
            self.logger.debug(f"Error setting control value ({control.name}): {e}")
            return False
        except OSError as e:
            # The kernel or the camera rejected the value. Writing a manual control
            # while its auto mode seemingly gives EACCES on some kernels.
            # Can be either a PermissionError or a base OSError.
            level = (
                logging.DEBUG
                if e.errno in (errno.EACCES, errno.EILSEQ)
                else logging.WARNING
            )
            self.logger.log(level, f"Error setting control value ({control.name}): {e}")
            return False
        for ctrl in self.controls:
            if ctrl.control_id == control_id:
                ctrl.value = value
                break

        return True

    # get an option
    def get_option(self, opt: str) -> Any:
        if opt in self._options:
            return self._options[opt].get_value()
        return None

    # set an option
    def set_option(self, opt: str, value: Any, from_save=False) -> None:
        self.logger.debug(f"Setting option - {opt} to {value}")
        if opt in self._options and not (
            from_save and not self._options[opt].load_from_save
        ):
            self._options[opt].set_value(value)

    def remove_device(self) -> None:
        pass

    def _fmt_log(self, message: str) -> str:
        return f"{self.bus_info} - {message}"
