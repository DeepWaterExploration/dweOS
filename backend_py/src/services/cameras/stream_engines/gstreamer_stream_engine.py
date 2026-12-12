import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime

from backend_py.src.models import StreamEncodeTypeEnum, StreamTypeEnum
from backend_py.src.services.recordings import RecordingsService

from ..synchronized_camera import CopiedFrame
from .base_stream_engine import BaseStreamEngine
from .stream import Stream


MULTIPART_BOUNDARY = "dwejpegtap"


class GStreamerPipelineBuilder:
    """
    Responsible for creation of GStreamer pipelines based on a Stream configuraiton
    """

    @classmethod
    def build(cls, stream: Stream, tap_jpeg: bool = False) -> str:
        source = cls._build_source(stream)
        caps = GStreamerPipelineBuilder._construct_caps(stream)
        payload = GStreamerPipelineBuilder._build_payload(stream)
        sink = GStreamerPipelineBuilder._build_sink(
            stream, RecordingsService.BASE_PATH, RecordingsService.SPLIT_DURATION_S
        )
        if tap_jpeg and cls.can_tap_jpeg(stream):
            # HACK (software AE testing): tee the camera JPEGs to stdout as
            # multipart so the backend can meter them. The leaky queue drops
            # frames instead of stalling the stream if the reader falls behind
            return (
                f"{source} ! {caps} ! tee name=jpegtap "
                f"jpegtap. ! queue ! {payload} ! {sink} "
                "jpegtap. ! queue leaky=downstream max-size-buffers=2 ! "
                f"multipartmux boundary={MULTIPART_BOUNDARY} ! fdsink fd=1"
            )
        return f"{source} ! {caps} ! {payload} ! {sink}"

    @staticmethod
    def can_tap_jpeg(stream: Stream) -> bool:
        return stream.encode_type in (
            StreamEncodeTypeEnum.MJPG,
            StreamEncodeTypeEnum.SOFTWARE_H264,
        )

    @staticmethod
    def _get_format(stream: Stream) -> str:
        match stream.encode_type:
            case StreamEncodeTypeEnum.H264:
                return "video/x-h264"
            case StreamEncodeTypeEnum.MJPG:
                return "image/jpeg"
            case StreamEncodeTypeEnum.SOFTWARE_H264:
                return "image/jpeg"  # from jpeg to h.264
            case _:
                return ""

    @staticmethod
    def _build_source(stream: Stream) -> str:
        return f"v4l2src device={stream.device_path}"

    @staticmethod
    def _construct_caps(stream: Stream) -> str:
        return (
            f"{GStreamerPipelineBuilder._get_format(stream)},width={stream.width},"
            f"height={stream.height},framerate={stream.interval.denominator}/{stream.interval.numerator}"
        )

    @staticmethod
    def _build_payload(stream: Stream) -> str:
        match stream.encode_type:
            case StreamEncodeTypeEnum.H264:
                if stream.stream_type == StreamTypeEnum.RECORDING:
                    return (
                        f"h264parse ! video/x-h264,width={stream.width},"
                        f"height={stream.height},"
                        f"framerate={stream.interval.denominator}/"
                        f"{stream.interval.numerator} ! queue"
                    )
                else:
                    return "h264parse ! queue ! rtph264pay config-interval=10 pt=96"
            case StreamEncodeTypeEnum.MJPG:
                if stream.stream_type == StreamTypeEnum.RECORDING:
                    return "queue"
                else:
                    return "rtpjpegpay"
            case StreamEncodeTypeEnum.SOFTWARE_H264:
                if stream.stream_type == StreamTypeEnum.RECORDING:
                    # FIXME: This was done to make it not exceed the 88 char limit for
                    # ruff. It looks bad, and can be solved with a better formatting
                    # system.
                    return (
                        "jpegdec ! queue ! "
                        "x264enc byte-stream=false tune=zerolatency "
                        f"bitrate={stream.software_h264_bitrate} "
                        "speed-preset=ultrafast ! "
                        "h264parse ! video/x-h264,"
                        f"width={stream.width},height={stream.height},"
                        f"framerate={stream.interval.denominator}"
                        f"/{stream.interval.numerator} ! queue"
                    )
                else:
                    return (
                        "jpegdec ! queue ! x264enc byte-stream=true "
                        f"tune=zerolatency bitrate={stream.software_h264_bitrate} "
                        "speed-preset=ultrafast ! rtph264pay "
                        "config-interval=10 pt=96"
                    )
            case _:
                return ""

    @staticmethod
    def _build_sink(
        stream: Stream, recording_directory: str, split_duration_s: int = 0
    ) -> str:
        match stream.stream_type:
            case StreamTypeEnum.UDP:
                if len(stream.endpoints) == 0:
                    return "fakesink"
                sink = "multiudpsink sync=true clients="
                sink += ",".join(f"{e.host}:{e.port}" for e in stream.endpoints)
                return sink
            case StreamTypeEnum.RECORDING:
                extension = "mkv"
                timestamp = datetime.now().strftime("%F-%T")
                fixed_bus_info = stream.bus_info.replace(".", "_")
                # splitmuxsink fills in the segment number
                segment = "_%02d" if split_duration_s > 0 else ""
                unique_filename = f"{fixed_bus_info}__{timestamp}{segment}.{extension}"
                unique_path = os.path.join(recording_directory, unique_filename)
                stream.file_path = unique_path
                # A max-size-time of 0 never splits
                # See: https://gstreamer.freedesktop.org/documentation/multifile/splitmuxsink.html?gi-language=c#splitmuxsink:max-size-time
                return (
                    f'splitmuxsink location="{unique_path}" '
                    "muxer-factory=matroskamux "
                    'muxer-properties="properties,streamable=true" '
                    f"max-size-time={split_duration_s * 1_000_000_000}"
                )
            case _:
                return ""


class GStreamerProcessEngine(BaseStreamEngine):
    """
    GStreamer stream Engine
    """

    def __init__(
        self, streams: list[Stream], error_callback: Callable[[str], None]
    ) -> None:
        super().__init__(streams, error_callback)

        self._process: subprocess.Popen | None = None
        self._error_thread: threading.Thread | None = None
        self._tap_thread: threading.Thread | None = None
        # HACK (software AE testing): only one stream can own stdout
        self._tap_jpeg = len(streams) == 1 and GStreamerPipelineBuilder.can_tap_jpeg(
            streams[0]
        )
        self._lock = threading.RLock()
        self.started = False

    def start(self) -> None:
        with self._lock:
            self.logger.info(
                "Starting stream for devices: "
                f"{', '.join([stream.device_path for stream in self.streams])}"
            )
            if self.started:
                self.stop()
            self.started = True
            self._run_pipeline()

    def _run_pipeline(self) -> None:
        pipeline_str = self._construct_pipeline()
        self.logger.info(pipeline_str)
        has_recording_stream = any(
            stream.stream_type == StreamTypeEnum.RECORDING for stream in self.streams
        )
        args = ["gst-launch-1.0"]
        if has_recording_stream:
            args.append("-e")  # EOS on shutdown
        if self._tap_jpeg:
            # -q keeps gst-launch's progress messages out of the frame data
            args.append("-q")
        self._process = subprocess.Popen(
            [*args, *pipeline_str.split(" ")],
            stdout=subprocess.PIPE if self._tap_jpeg else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._error_thread = threading.Thread(target=self._monitor_stderr)
        self._error_thread.start()
        if self._tap_jpeg:
            self._tap_thread = threading.Thread(
                target=self._read_jpeg_tap, args=(self._process,), daemon=True
            )
            self._tap_thread.start()

    def stop(self) -> None:
        with self._lock:
            if not self.started or not self._process:
                return

            self.logger.info("Stopping stream")
            self.started = False

            # For recording streams, send EOS to properly finalize the file
            has_recording_stream = any(
                stream.stream_type == StreamTypeEnum.RECORDING
                for stream in self.streams
            )

            try:
                if has_recording_stream:
                    self._process.send_signal(signal.SIGINT)  # EOS signal
                    self._process.wait(timeout=10)
                else:
                    self._process.terminate()
                    self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.logger.warning("Shutdown timed out, force killing...")
                self._process.kill()
                self._process.wait()
            except Exception as e:
                self.logger.error(f"Error during stop: {e}")
                self._process.kill()
            finally:
                if self._process.stderr:
                    self._process.stderr.close()
                self._process = None

    def _construct_pipeline(self) -> str:
        parts = [
            GStreamerPipelineBuilder.build(s, tap_jpeg=self._tap_jpeg)
            for s in self.streams
        ]
        return " ".join(parts)

    def _read_jpeg_tap(self, process: subprocess.Popen) -> None:
        """
        HACK (software AE testing): parse the multipart JPEGs on stdout and emit
        each one as a single-frame "frames" event, like the synchronized engine
        """
        # stderr is text mode, stdout must be read as bytes
        stdout = process.stdout.buffer if process.stdout else None  # type: ignore[union-attr]
        if stdout is None:
            return
        stream = self.streams[0]
        marker = f"--{MULTIPART_BOUNDARY}".encode()
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                if line.strip() != marker:
                    continue  # resync on the next boundary
                length = None
                while True:
                    header = stdout.readline()
                    if not header or not header.strip():
                        break
                    name, _, value = header.decode("latin-1").partition(":")
                    if name.strip().lower() == "content-length":
                        length = int(value.strip())
                if length is None:
                    continue
                data = stdout.read(length)
                if len(data) < length:
                    break
                frame = CopiedFrame(
                    data=data,
                    width=stream.width,
                    height=stream.height,
                    pixel_format=0,
                    # Arrival time, not capture time. The AE only uses it to
                    # skip frames from before its last write
                    timestamp_us=time.monotonic_ns() // 1000,
                )
                self.emit("frames", [frame])
        except Exception:
            self.logger.exception("JPEG tap reader failed")

    def _monitor_stderr(self) -> None:
        error_block = []

        if not self._process or not self._process.stderr:
            self.logger.error(
                "Unable to monitor stderr for process. "
                "Is the GStreamer process running?"
            )
            return

        for stderr_line in iter(self._process.stderr.readline, ""):
            line_stripped = stderr_line.strip()

            # Log all stderr output but only stop on actual errors
            if any(
                error_keyword in line_stripped.lower()
                for error_keyword in ["error", "failed", "warning", "critical"]
            ):
                error_block.append(line_stripped)

        if self._process:
            self._process.wait()
            return_code = self._process.returncode

            if self.started and return_code != 0:
                self.logger.error(
                    f"GStreamer process crashed with return code: {return_code}"
                )

                for error in error_block:
                    self.logger.error(error)

                # Construct error message
                error_msg = f"Process exited with code {return_code}."

                self.emit_error(error_msg)

                # Reset state
                with self._lock:
                    self.started = False
                    self._process = None
