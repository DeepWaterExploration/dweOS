"""
mono_jpeg_stream_engine.py

HACK (software AE testing): streams one MJPEG camera without GStreamer.
Captures with V4L2Camera, emits each frame as a one-frame "frames" event (so
the software AE can meter it) and sends it as standard RTP/JPEG (RFC 2435),
the same as `rtpjpegpay`. Receivers that worked with the GStreamer pipeline
(`udpsrc ! application/x-rtp,encoding-name=JPEG ! rtpjpegdepay`) still work.
"""

import socket
import struct
import threading
import time

from ..synchronized_camera import CopiedFrame, V4L2Camera
from .base_stream_engine import BaseStreamEngine

MTU = 1400
RTP_PAYLOAD_TYPE = 26  # JPEG
RTP_CLOCK_HZ = 90_000
SSRC = 0x445745  # "DWE"


class JpegParseError(ValueError):
    pass


def parse_jpeg(data: bytes) -> tuple[int, int, int, list[bytes], int, int]:
    """
    Split a baseline JPEG into what RFC 2435 sends.

    Returns (type, width, height, quantization tables, restart interval,
    offset of the entropy-coded data). The tables are in the order the
    components use them (luma, then chroma).
    """
    if data[:2] != b"\xff\xd8":
        raise JpegParseError("Missing SOI")

    tables: dict[int, bytes] = {}
    table_order: list[int] = []
    width = height = 0
    rtp_type: int | None = None
    restart_interval = 0

    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            raise JpegParseError(f"Expected a marker at {pos}")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        length = struct.unpack_from(">H", data, pos + 2)[0]
        segment = data[pos + 4 : pos + 2 + length]

        if marker == 0xDB:  # DQT, possibly several tables
            i = 0
            while i < len(segment):
                precision, table_id = segment[i] >> 4, segment[i] & 0x0F
                size = 128 if precision else 64
                tables[table_id] = segment[i + 1 : i + 1 + size]
                i += 1 + size
        elif marker in (0xC0, 0xC1):  # baseline / extended sequential SOF
            height, width = struct.unpack_from(">HH", segment, 1)
            components = segment[5]
            if components != 3:
                raise JpegParseError(
                    f"{components} component JPEG, RFC 2435 needs 3 (YUV)"
                )
            for c in range(components):
                table_id = segment[6 + c * 3 + 2]
                if table_id not in table_order:
                    table_order.append(table_id)
            luma_sampling = segment[6 + 1]
            if luma_sampling == 0x21:
                rtp_type = 0  # 4:2:2
            elif luma_sampling == 0x22:
                rtp_type = 1  # 4:2:0
            else:
                raise JpegParseError(f"Unsupported sampling 0x{luma_sampling:02x}")
        elif 0xC2 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            raise JpegParseError(f"Unsupported SOF 0x{marker:02x}")
        elif marker == 0xDD:  # DRI
            restart_interval = struct.unpack_from(">H", segment)[0]
        elif marker == 0xDA:  # SOS, the scan data follows
            if rtp_type is None:
                raise JpegParseError("SOS before SOF")
            if width > 2040 or height > 2040:
                raise JpegParseError("RFC 2435 is limited to 2040x2040")
            quant = [tables[t] for t in table_order]
            return (
                rtp_type,
                width,
                height,
                quant,
                restart_interval,
                pos + 2 + length,
            )
        pos += 2 + length

    raise JpegParseError("Missing SOS")


def packetize(
    data: bytes, timestamp: int, sequence: int, mtu: int = MTU
) -> tuple[list[bytes], int]:
    """
    RFC 2435 packets for one JPEG frame. Returns (packets, next sequence number)
    """
    rtp_type, width, height, quant, restart_interval, scan_start = parse_jpeg(data)
    scan = memoryview(data)[scan_start:]

    if restart_interval:
        rtp_type += 64
        # F=1, L=1, restart count 0x3FFF: every packet holds whole intervals
        restart_header = struct.pack(">HH", restart_interval, 0xFFFF)
    else:
        restart_header = b""

    # Q=255: the quantization tables travel in the first packet
    precision = sum(1 << i for i, t in enumerate(quant) if len(t) == 128)
    table_data = b"".join(quant)
    quant_header = struct.pack(">BBH", 0, precision, len(table_data)) + table_data

    packets = []
    offset = 0
    while offset < len(scan):
        main_header = struct.pack(
            ">B3sBBBB",
            0,
            offset.to_bytes(3, "big"),
            rtp_type,
            255,
            width // 8,
            height // 8,
        )
        header = main_header + restart_header
        if offset == 0:
            header += quant_header

        room = mtu - 12 - len(header)
        chunk = scan[offset : offset + room]
        offset += len(chunk)
        marker = 0x80 if offset >= len(scan) else 0
        rtp = struct.pack(
            "!BBHII", 0x80, marker | RTP_PAYLOAD_TYPE, sequence, timestamp, SSRC
        )
        packets.append(rtp + header + chunk)
        sequence = (sequence + 1) & 0xFFFF
    return packets, sequence


class MonoJpegStreamEngine(BaseStreamEngine):
    """
    One MJPEG camera, captured in Python and sent as RTP/JPEG over UDP
    """

    def __init__(self, streams, error_callback) -> None:
        super().__init__(streams, error_callback)
        self.stream = streams[0]
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.camera: V4L2Camera | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._sequence = 0
        self._parse_error: str | None = None

    def start(self) -> None:
        self.logger.info("Starting mono JPEG stream: %s", self.stream.device_path)
        try:
            self.camera = V4L2Camera(
                self.stream.device_path,
                self.stream.width,
                self.stream.height,
                self.stream.interval.denominator,
            )
        except OSError as e:
            self.logger.error("Unable to open camera: '%s'", e)
            self.emit_error(e.strerror or str(e))
            return

        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join()
        self._thread = None
        if self.camera:
            self.camera.close()
            self.camera = None

    def _loop(self) -> None:
        assert self.camera
        while self._running:
            frame = self.camera.grab_copied_frame(blocking=True, timeout_s=1)
            if self.camera.critical_error:
                self._running = False
                self.emit_error("Camera has critical exception")
                return
            if frame is None:
                continue

            # Listeners must return quickly, they run on the capture thread
            self.emit("frames", [frame])
            self._send(frame)

    def _send(self, frame: CopiedFrame) -> None:
        endpoints = self.stream.endpoints
        if not endpoints:
            return
        timestamp = (frame.timestamp_us * RTP_CLOCK_HZ // 1_000_000) & 0xFFFFFFFF
        if not timestamp:
            timestamp = int(time.monotonic() * RTP_CLOCK_HZ) & 0xFFFFFFFF
        try:
            packets, self._sequence = packetize(frame.data, timestamp, self._sequence)
        except (JpegParseError, KeyError, struct.error, IndexError) as e:
            # Log each kind of error once, not every frame
            if str(e) != self._parse_error:
                self._parse_error = str(e)
                self.logger.error("Unable to packetize JPEG: %s", e)
            return
        for endpoint in endpoints:
            address = (endpoint.host, endpoint.port)
            for packet in packets:
                try:
                    self.socket.sendto(packet, address)
                except OSError as e:
                    self.logger.debug("Send to %s failed: %s", address, e)
                    break
