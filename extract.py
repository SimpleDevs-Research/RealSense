"""Extract independent RealSense .bag streams and optional derived MP4s.

Requires numpy, opencv-python, pyrealsense2, tqdm. Metadata JSON is optional.
Each recorded frame is saved once, with its SDK timestamp and clock domain.
Depth PNGs preserve uint16 depth units; motion CSVs retain SDK SI units.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
import csv
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import struct
import threading
import time

import cv2
import numpy as np
import pyrealsense2 as rs
from tqdm import tqdm


def save_png(path, array):
    if not cv2.imwrite(str(path), array):
        raise IOError('Could not write {}'.format(path))


STREAM_NAMES = {
    'color': 'color', 'depth': 'depth_raw', 'infrared': 'infrared',
    'confidence': 'confidence', 'accel': 'accelerometer', 'gyro': 'gyroscope',
}
VIDEO_FIELDS = ['frame_number', 'timestamp_ms', 'timestamp_domain', 'path']
MOTION_FIELDS = ['frame_number', 'timestamp_ms', 'timestamp_domain', 'x', 'y', 'z']


def stream_kind(profile):
    return str(profile.stream_type()).split('.')[-1]


def bag_message_counts(bag_path):
    """Count native RealSense data messages from the ROS bag index, without decoding frames."""
    def read_fields(data):
        fields = {}
        offset = 0
        while offset < len(data):
            size = struct.unpack_from('<I', data, offset)[0]
            offset += 4
            if size == 0 or offset + size > len(data):
                raise ValueError('Invalid ROS bag record header')
            key, value = data[offset:offset + size].split(b'=', 1)
            fields[key] = value
            offset += size
        return fields

    counts = Counter()
    topics = {}
    file_size = bag_path.stat().st_size
    with bag_path.open('rb') as bag:
        if bag.readline(32) != b'#ROSBAG V2.0\n':
            return {}
        while bag.tell() < file_size:
            position = bag.tell()
            size_bytes = bag.read(4)
            if len(size_bytes) != 4:
                raise ValueError('Truncated bag record at byte {}'.format(position))
            header_size = struct.unpack('<I', size_bytes)[0]
            if header_size > file_size - bag.tell() - 4:
                raise ValueError('Truncated bag header at byte {}'.format(position))
            header = read_fields(bag.read(header_size))
            data_size = struct.unpack('<I', bag.read(4))[0]
            if data_size > file_size - bag.tell():
                raise ValueError('Truncated bag data at byte {}'.format(position))
            if header.get(b'op') == b'\x04':
                connection = struct.unpack('<I', header[b'conn'])[0]
                counts[connection] += struct.unpack('<I', header[b'count'])[0]
            elif header.get(b'op') == b'\x07':
                connection = struct.unpack('<I', header[b'conn'])[0]
                topics[connection] = header[b'topic'].decode('utf-8')
            bag.seek(data_size, 1)

    result = Counter()
    for connection, topic in topics.items():
        match = re.fullmatch(
            r'/device_\d+/sensor_\d+/(Color|Depth|Infrared|Confidence|Accel|Gyro)_(\d+)/(?:image|imu)/data',
            topic, re.IGNORECASE)
        if match:
            result[(match.group(1).lower(), int(match.group(2)))] += counts[connection]
    return dict(result)


def profile_metadata(sensor, profile, name, sensor_index):
    kind = stream_kind(profile)
    metadata = dict(name=name, stream_type=kind, stream_index=profile.stream_index(),
                    sensor_index=sensor_index, format=str(profile.format()),
                    fps=profile.fps())
    if sensor.supports(rs.camera_info.name):
        metadata['sensor_name'] = sensor.get_info(rs.camera_info.name)
    if profile.is_video_stream_profile():
        video = profile.as_video_stream_profile()
        metadata.update(width=video.width(), height=video.height())
        try:
            i = video.get_intrinsics()
            metadata['intrinsics'] = dict(width=i.width, height=i.height, fx=i.fx, fy=i.fy,
                                          ppx=i.ppx, ppy=i.ppy, model=str(i.model),
                                          coeffs=list(i.coeffs))
        except RuntimeError:
            pass
    if kind == 'depth':
        try:
            metadata['depth_scale_m_per_unit'] = sensor.as_depth_sensor().get_depth_scale()
        except RuntimeError:
            pass
    elif kind in ('accel', 'gyro'):
        metadata['units'] = 'm/s^2' if kind == 'accel' else 'rad/s'
    return metadata


class StreamOutput:
    def __init__(self, root, sensor, profile, name, sensor_index, stack, make_videos):
        self.name = name
        self.kind = stream_kind(profile)
        self.profile = profile
        self.metadata = profile_metadata(sensor, profile, name, sensor_index)
        self.count = 0
        self.video_records = []
        self.derived_error = None
        self.motion = self.kind in ('accel', 'gyro')
        if self.motion:
            csv_path = root / (name + '.csv')
            fields = MOTION_FIELDS
        else:
            self.directory = root / name
            self.directory.mkdir()
            csv_path = root / (name + '_timestamps.csv')
            fields = VIDEO_FIELDS
        self.metadata['csv'] = csv_path.name
        self.writer = csv.DictWriter(stack.enter_context(csv_path.open('w', newline='', encoding='utf-8')),
                                     fieldnames=fields)
        self.writer.writeheader()
        self.make_video = make_videos and self.kind in ('color', 'depth')
        if self.make_video and self.kind == 'depth':
            self.colorizer = rs.colorizer()
            self.visual_name = name.replace('depth_raw', 'depth_colorized', 1)
            self.visual_directory = root / 'derived' / self.visual_name
            self.visual_directory.mkdir(parents=True)
            self.visual_writer = csv.DictWriter(
                stack.enter_context((root / 'derived' / (self.visual_name + '_timestamps.csv')).open(
                    'w', newline='', encoding='utf-8')), fieldnames=VIDEO_FIELDS)
            self.visual_writer.writeheader()

    def save_video_frame(self, frame):
        pixels = np.asanyarray(frame.get_data())
        fmt = frame.get_profile().format()
        stem = self.directory / '{:09d}'.format(self.count)
        if fmt == rs.format.rgb8:
            pixels = cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)
        elif fmt == rs.format.rgba8:
            pixels = cv2.cvtColor(pixels, cv2.COLOR_RGBA2BGRA)
        if fmt in (rs.format.rgb8, rs.format.bgr8, rs.format.rgba8, rs.format.bgra8,
                   rs.format.z16, rs.format.y8, rs.format.y16, rs.format.raw8):
            if fmt == rs.format.z16 and pixels.dtype != np.uint16:
                raise ValueError('Expected uint16 depth; received {}'.format(pixels.dtype))
            path = stem.with_suffix('.png')
            save_png(path, pixels)
        elif fmt == rs.format.mjpeg:
            path = stem.with_suffix('.jpg')
            path.write_bytes(pixels.tobytes())
        else:
            # Retain packed YUV and other formats without a lossy color conversion.
            path = stem.with_suffix('.npy')
            np.save(path, pixels, allow_pickle=False)
        return path

    def write_frame(self, frame):
        row = dict(frame_number=int(frame.get_frame_number()),
                   timestamp_ms=float(frame.get_timestamp()),
                   timestamp_domain=str(frame.get_frame_timestamp_domain()))
        if self.motion:
            data = frame.as_motion_frame().get_motion_data()
            row.update(x=float(data.x), y=float(data.y), z=float(data.z))
            self.writer.writerow(row)
        else:
            path = self.save_video_frame(frame)
            row['path'] = str(path)
            self.writer.writerow(row)
            if self.make_video and self.kind == 'color':
                self.video_records.append(row)
            elif self.make_video and self.derived_error is None:
                try:
                    visual = np.asanyarray(self.colorizer.colorize(frame).get_data())
                    visual = cv2.cvtColor(visual, cv2.COLOR_RGB2BGR)
                    visual_path = self.visual_directory / ('{:09d}.png'.format(self.count))
                    save_png(visual_path, visual)
                    visual_row = dict(row, path=str(visual_path))
                    self.visual_writer.writerow(visual_row)
                    self.video_records.append(visual_row)
                except Exception as error:
                    self.derived_error = str(error)
        self.count += 1


def read_video_image(record, metadata):
    path = Path(record['path'])
    if path.suffix != '.npy':
        return cv2.imread(str(path), cv2.IMREAD_COLOR)
    pixels = np.load(path, allow_pickle=False)
    if metadata['format'] in ('format.yuyv', 'format.uyvy'):
        pixels = pixels.reshape(metadata['height'], metadata['width'], 2)
        code = cv2.COLOR_YUV2BGR_YUY2 if metadata['format'] == 'format.yuyv' else cv2.COLOR_YUV2BGR_UYVY
        return cv2.cvtColor(pixels, code)
    raise ValueError('MP4 generation is unavailable for {}'.format(metadata['format']))


def even_size(value):
    """Round a positive dimension up to the nearest even pixel count."""
    return max(2, int(math.ceil(value / 2.0)) * 2)


def video_geometry(source_width, source_height, width=None, height=None, aspect_ratio=None):
    """Resolve MP4 canvas size and whether to letterbox rather than stretch."""
    if aspect_ratio is None:
        preserve = width is None or height is None
    else:
        preserve = aspect_ratio
    if not preserve and (width is None or height is None):
        raise ValueError('Both --width and --height are required when --aspect-ratio false')
    if width is None and height is None:
        return even_size(source_width), even_size(source_height), preserve
    if width is None:
        width = height * source_width / source_height
    elif height is None:
        height = width * source_height / source_width
    return even_size(width), even_size(height), preserve


def resize_for_video(image, output_width, output_height, preserve):
    h, w = image.shape[:2]
    if not preserve:
        interpolation = cv2.INTER_AREA if output_width < w or output_height < h else cv2.INTER_LINEAR
        return cv2.resize(image, (output_width, output_height), interpolation=interpolation)
    scale = min(output_width / w, output_height / h)
    target_w = max(1, min(output_width, int(round(w * scale))))
    target_h = max(1, min(output_height, int(round(h * scale))))
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
    resized = cv2.resize(image, (target_w, target_h), interpolation=interpolation)
    canvas = np.zeros((output_height, output_width, 3), dtype=np.uint8)
    x = (output_width - target_w) // 2
    y = (output_height - target_h) // 2
    canvas[y:y + target_h, x:x + target_w] = resized
    return canvas


def write_video(records, output, fps, width=None, height=None, aspect_ratio=None, metadata=None):
    """Encode one video frame per recorded image with microsecond presentation timestamps."""
    import av

    if not records:
        return
    times = np.asarray([r['timestamp_ms'] for r in records], dtype=np.float64)
    if not np.all(np.isfinite(times)):
        raise ValueError('Non-finite video timestamps')
    if len({r.get('timestamp_domain') for r in records}) > 1:
        raise ValueError('Video timestamps use multiple clock domains')
    time_base = Fraction(1, 1000000)
    pts = [int(round((timestamp - times[0]) * 1000)) for timestamp in times]
    intervals = np.diff(pts)
    # MP4 requires strictly increasing presentation timestamps. Leave the raw
    # recording intact if its timestamps cannot be represented in this timeline.
    if np.any(intervals <= 0):
        raise ValueError('Recorded timestamps are not strictly increasing at MP4 timestamp resolution')
    last_duration = int(round(np.median(intervals))) if len(intervals) else int(round(1000000 / fps))
    durations = dict(zip(pts, [*intervals, max(1, last_duration)]))
    first = read_video_image(records[0], metadata)
    if first is None:
        raise IOError('Cannot read {}'.format(records[0]['path']))
    source_height, source_width = first.shape[:2]
    output_width, output_height, preserve = video_geometry(
        source_width, source_height, width, height, aspect_ratio)

    with av.open(str(output), mode='w') as container:
        stream = container.add_stream('libx264', rate=Fraction(str(fps)).limit_denominator(100000))
        stream.width = output_width
        stream.height = output_height
        stream.pix_fmt = 'yuv420p'
        stream.time_base = time_base
        stream.codec_context.time_base = time_base
        stream.codec_context.max_b_frames = 0

        def mux(packet):
            packet.duration = int(Fraction(int(durations[int(packet.pts * packet.time_base / time_base)]))
                                  * time_base / packet.time_base)
            container.mux(packet)

        for record, timestamp in tqdm(zip(records, pts), total=len(records),
                                      desc='Encoding {}'.format(output.name)):
            image = read_video_image(record, metadata)
            if image is None or image.shape[:2] != (source_height, source_width):
                raise IOError('Missing or inconsistent frame {}'.format(record['path']))
            image = resize_for_video(image, output_width, output_height, preserve)
            frame = av.VideoFrame.from_ndarray(image, format='bgr24')
            frame.pts = timestamp
            frame.time_base = time_base
            for packet in stream.encode(frame):
                mux(packet)
        for packet in stream.encode():
            mux(packet)

    duration = (pts[-1] + durations[pts[-1]]) / 1000000
    with av.open(str(output)) as container:
        actual_pts = [int(round(frame.pts * frame.time_base / time_base))
                      for frame in container.decode(video=0)]
    if actual_pts != pts:
        raise RuntimeError('Encoded video presentation timestamps differ from requested timestamps')
    print('Wrote {}: {} frames, {:.3f} s (VFR)'.format(output, len(pts), duration))
    return dict(path=str(output), timing='variable', nominal_fps=fps,
                average_fps=len(pts) / duration, frame_count=len(pts),
                start_timestamp_ms=float(times[0]), duration_seconds=duration,
                timestamp_domain=records[0].get('timestamp_domain'),
                timestamp_adjustments=0, time_base='1/1000000',
                final_frame_display_duration_us=int(durations[pts[-1]]),
                final_frame_duration_source='median_recorded_interval' if len(intervals) else 'nominal_frame_rate')

def extract(bag_path, output_dir, fps=None, timeout_ms=10000, max_timeouts=3, streams="all",
            width=None, height=None, aspect_ratio=None, make_videos=True):
    bag_path = Path(bag_path).expanduser().resolve()
    if not bag_path.is_file():
        raise FileNotFoundError(str(bag_path))
    if timeout_ms <= 0 or max_timeouts <= 0:
        raise ValueError('Playback timeout settings must be positive')
    selected = {
        'all': set(STREAM_NAMES), 'both': {'color', 'depth'}, 'motion': {'accel', 'gyro'}
    }.get(streams, {streams})
    expected = {key: count for key, count in bag_message_counts(bag_path).items()
                if key[0] in selected}
    output_dir = Path(output_dir).expanduser().resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError('Output directory is not empty: {}'.format(output_dir))

    context = rs.context()
    device = context.load_device(str(bag_path))
    playback = device.as_playback()
    playback.set_real_time(False)
    playback.pause()
    done = threading.Event()
    errors = []
    last_activity = time.monotonic()
    outputs = []
    opened = []
    started = []
    names = set()

    def status_changed(status):
        if status == rs.playback_status.stopped:
            done.set()

    def on_frame(frame, stream_outputs):
        nonlocal last_activity
        if errors:
            return
        try:
            stream_outputs[frame.get_profile().unique_id()].write_frame(frame)
            last_activity = time.monotonic()
        except Exception as error:
            errors.append(error)
            done.set()

    playback.set_status_changed_callback(status_changed)
    output_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            for sensor_index, sensor in enumerate(device.query_sensors()):
                profiles = [p for p in sensor.get_stream_profiles() if stream_kind(p) in selected]
                if not profiles:
                    continue
                stream_outputs = {}
                for profile in profiles:
                    kind = stream_kind(profile)
                    index = profile.stream_index()
                    name = STREAM_NAMES[kind] + ('_{}'.format(index) if index else '')
                    if name in names:
                        name += '_sensor{}'.format(sensor_index)
                    if name in names:
                        name += '_{}'.format(profile.unique_id())
                    names.add(name)
                    output = StreamOutput(output_dir, sensor, profile, name, sensor_index, stack, make_videos)
                    outputs.append(output)
                    stream_outputs[profile.unique_id()] = output
                sensor.open(profiles)
                opened.append((sensor, stream_outputs))
            if not outputs:
                raise RuntimeError('No recorded streams match {}'.format(streams))
            for sensor, stream_outputs in opened:
                sensor.start(lambda frame, mapping=stream_outputs: on_frame(frame, mapping))
                started.append(sensor)
            print('Reading {} (independent non-real-time streams)'.format(bag_path))
            last_activity = time.monotonic()
            playback.resume()
            while not done.wait(timeout_ms / 1000):
                if time.monotonic() - last_activity >= timeout_ms * max_timeouts / 1000:
                    raise TimeoutError('Playback stopped delivering frames before EOF')
        finally:
            for sensor in reversed(started):
                try:
                    sensor.stop()
                except RuntimeError:
                    pass
            for sensor, _ in reversed(opened):
                sensor.close()

    if errors:
        raise RuntimeError('Frame extraction failed') from errors[0]
    observed = Counter()
    for output in outputs:
        observed[(output.kind, output.profile.stream_index())] += output.count
        print('{}: {} recorded frames'.format(output.name, output.count))
        output.metadata['frame_count'] = output.count
    mismatches = { '{}:{}'.format(*key): dict(expected=count, extracted=observed[key])
                   for key, count in expected.items() if observed[key] != count }
    depth = next((output.metadata for output in outputs if output.kind == 'depth'), {})
    manifest = dict(source=str(bag_path), selected_streams=streams,
                    depth_scale_m_per_unit=depth.get('depth_scale_m_per_unit'),
                    depth_intrinsics=depth.get('intrinsics'),
                    recorded_stream_fps={str(o.profile.stream_type()): o.profile.fps() for o in outputs},
                    frame_counts={o.name: o.count for o in outputs},
                    streams=[o.metadata for o in outputs],
                    recorded_message_counts={'{}:{}'.format(*key): count for key, count in expected.items()},
                    count_mismatches=mismatches, complete=bool(sum(observed.values())) and not mismatches,
                    derived_videos={}, derived_video_errors={})
    if device.supports(rs.camera_info.name):
        manifest['camera_name'] = device.get_info(rs.camera_info.name)
    manifest_path = output_dir / 'manifest.json'
    if manifest['complete'] and make_videos:
        for output in outputs:
            if not output.make_video or not output.count:
                continue
            name = output.name if output.kind == 'color' else output.visual_name
            try:
                if output.derived_error:
                    raise RuntimeError(output.derived_error)
                derived = output_dir / 'derived'
                derived.mkdir(exist_ok=True)
                manifest['derived_videos'][name] = write_video(
                    output.video_records, derived / (name + '.mp4'), fps or output.profile.fps() or 30,
                    width=width, height=height, aspect_ratio=aspect_ratio, metadata=output.metadata)
            except Exception as error:
                manifest['derived_video_errors'][name] = str(error)
                print('Could not generate {}: {}'.format(name, error))
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    if not manifest['complete']:
        raise RuntimeError('Incomplete extraction; see {}'.format(manifest_path))
    print('Extraction complete: {}'.format(output_dir))

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input_bag')
    parser.add_argument('input_metadata', nargs='?', help='Legacy argument (unused; streams detected from BAG)')
    parser.add_argument('--output', help='Output directory (default: BAG stem + _extracted)')
    parser.add_argument('--fps', type=float, help='Specify nominal encoder frame rate (recorded timestamps still determine playback timing)')
    parser.add_argument('--streams', choices=['all', 'color', 'depth', 'both', 'infrared', 'confidence', 'accel', 'gyro', 'motion'], default='all',
                        help='Streams to extract (default: all recorded streams)')
    parser.add_argument('--no-videos', action='store_true', help='Extract raw streams only')
    parser.add_argument('--width', type=int, help='MP4 output width (optional)')
    parser.add_argument('--height', type=int, help='MP4 output height (optional)')
    parser.add_argument('--aspect-ratio', choices=['true', 'false'],
                        help='Preserve original proportions (true: letterbox when both dimensions specified)')
    parser.add_argument('--timeout-ms', type=int, default=10000)
    parser.add_argument('--max-timeouts', type=int, default=3)
    args = parser.parse_args()
    if args.fps is not None and (not math.isfinite(args.fps) or args.fps <= 0):
        parser.error('--fps must be positive')
    if args.width is not None and args.width <= 0:
        parser.error('--width must be positive')
    if args.height is not None and args.height <= 0:
        parser.error('--height must be positive')
    if args.aspect_ratio == 'false' and (args.width is None or args.height is None):
        parser.error('--aspect-ratio false requires both --width and --height')
    extract(args.input_bag, args.output or str(Path(args.input_bag).with_suffix('')) + '_extracted',
            fps=args.fps, timeout_ms=args.timeout_ms, max_timeouts=args.max_timeouts, streams=args.streams,
            width=args.width, height=args.height,
            aspect_ratio=None if args.aspect_ratio is None else args.aspect_ratio == 'true',
            make_videos=not args.no_videos)
