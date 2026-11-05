"""Extract RealSense .bag RGB/depth frames and timestamp-correct CFR MP4s.

Requires numpy, opencv-python, pyrealsense2, tqdm. Metadata JSON is optional.
Depth PNGs preserve uint16 depth units; depth_scale is saved in manifest.json.
"""
import argparse
import csv
import json
import math
from pathlib import Path

import cv2
import numpy as np
import pyrealsense2 as rs
from tqdm import tqdm


def save_png(path, array):
    if not cv2.imwrite(str(path), array):
        raise IOError('Could not write {}'.format(path))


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


def write_video(records, output, fps, codec='mp4v', width=None, height=None, aspect_ratio=None):
    """Hold the most recently captured frame on a CFR timeline (timestamps in ms)."""
    if not records:
        return
    records = sorted(records, key=lambda r: (r['timestamp_ms'], r['frame_number']))
    times = np.asarray([r['timestamp_ms'] for r in records], dtype=np.float64)
    if np.any(np.diff(times) < 0):
        raise ValueError('Timestamps are not monotonic')
    if len(records) > 1:
        positive = np.diff(times)
        positive = positive[positive > 0]
        nominal_ms = float(np.median(positive)) if len(positive) else 1000.0 / fps
    else:
        nominal_ms = 1000.0 / fps
    duration_ms = max(1000.0 / fps, times[-1] - times[0] + nominal_ms)
    count = max(1, int(math.ceil(duration_ms * fps / 1000.0)))
    first = cv2.imread(records[0]['path'], cv2.IMREAD_COLOR)
    if first is None:
        raise IOError('Cannot read {}'.format(records[0]['path']))
    source_height, source_width = first.shape[:2]
    output_width, output_height, preserve = video_geometry(
        source_width, source_height, width, height, aspect_ratio)
    writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*codec), fps, (output_width, output_height))
    if not writer.isOpened():
        raise IOError('Cannot open video writer: {}'.format(output))
    current_index = -1
    current_image = None
    try:
        for k in tqdm(range(count), desc='Encoding {}'.format(output.name)):
            target_ms = times[0] + k * 1000.0 / fps
            while current_index + 1 < len(records) and times[current_index + 1] <= target_ms + 1e-6:
                current_index += 1
                current_image = cv2.imread(records[current_index]['path'], cv2.IMREAD_COLOR)
                if current_image is None or current_image.shape[:2] != (source_height, source_width):
                    raise IOError('Missing or inconsistent frame {}'.format(records[current_index]['path']))
            writer.write(resize_for_video(current_image, output_width, output_height, preserve))
    finally:
        writer.release()
    print('Wrote {}: {} frames, {:.3f} s'.format(output, count, count / fps))


def extract(bag_path, output_dir, fps=None, timeout_ms=10000, max_timeouts=3, streams="both",
            width=None, height=None, aspect_ratio=None):
    bag_path = Path(bag_path).expanduser().resolve()
    if not bag_path.is_file():
        raise FileNotFoundError(str(bag_path))
    output_dir = Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    selected = {'color', 'depth'} if streams == 'both' else {streams}
    enabled_outputs = (('color',) if 'color' in selected else ()) + (('depth_colorized', 'depth_raw') if 'depth' in selected else ())
    folders = {key: output_dir / key for key in enabled_outputs}
    for folder in folders.values():
        folder.mkdir(exist_ok=True)

    config = rs.config()
    config.enable_device_from_file(str(bag_path), repeat_playback=False)
    pipeline = rs.pipeline()
    records = {key: [] for key in enabled_outputs}
    colorizer = rs.colorizer()
    profile = None
    depth_scale = None
    depth_intrinsics = None
    stream_fps = {}
    timeouts = 0
    try:
        profile = pipeline.start(config)
        playback = profile.get_device().as_playback()
        playback.set_real_time(False)
        try:
            depth_scale = profile.get_device().first_depth_sensor().get_depth_scale()
        except RuntimeError:
            pass
        for stream in profile.get_streams():
            vsp = stream.as_video_stream_profile()
            if stream.stream_type() in (rs.stream.color, rs.stream.depth):
                stream_fps[str(stream.stream_type())] = int(vsp.fps())
        print('Reading {} (non-real-time playback)'.format(bag_path))
        while True:
            success, frameset = pipeline.try_wait_for_frames(timeout_ms)
            if not success:
                timeouts += 1
                if playback.current_status() == rs.playback_status.stopped:
                    print('Reached end of recording.')
                    break
                if timeouts >= max_timeouts:
                    raise TimeoutError('Playback timed out {} times without reaching EOF'.format(timeouts))
                continue
            timeouts = 0
            for kind, frame in ((('color', frameset.get_color_frame()),) if 'color' in selected else ()) + ((('depth', frameset.get_depth_frame()),) if 'depth' in selected else ()):
                if not frame:
                    continue
                ts = float(frame.get_timestamp())
                number = int(frame.get_frame_number())
                if kind == 'color':
                    pixels = np.asanyarray(frame.get_data())
                    fmt = frame.get_profile().format()
                    if fmt == rs.format.rgb8:
                        pixels = cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)
                    elif fmt == rs.format.bgr8:
                        pass
                    elif fmt == rs.format.rgba8:
                        pixels = cv2.cvtColor(pixels, cv2.COLOR_RGBA2BGR)
                    elif fmt == rs.format.bgra8:
                        pixels = cv2.cvtColor(pixels, cv2.COLOR_BGRA2BGR)
                    else:
                        raise ValueError('Unsupported color format: {}'.format(fmt))
                    path = folders['color'] / ('{:09d}.png'.format(len(records['color'])))
                    save_png(path, pixels)
                    records['color'].append(dict(frame_number=number, timestamp_ms=ts, path=str(path)))
                else:
                    raw = np.asanyarray(frame.get_data())
                    if raw.dtype != np.uint16:
                        raise ValueError('Expected uint16 depth; received {}'.format(raw.dtype))
                    if depth_intrinsics is None:
                        i = frame.get_profile().as_video_stream_profile().get_intrinsics()
                        depth_intrinsics = dict(width=i.width, height=i.height, fx=i.fx, fy=i.fy, ppx=i.ppx, ppy=i.ppy)
                    raw_path = folders['depth_raw'] / ('{:09d}.png'.format(len(records['depth_raw'])))
                    save_png(raw_path, raw)
                    records['depth_raw'].append(dict(frame_number=number, timestamp_ms=ts, path=str(raw_path)))
                    visual = np.asanyarray(colorizer.colorize(frame).get_data())
                    # RealSense colorizer returns RGB8 pixels.
                    visual = cv2.cvtColor(visual, cv2.COLOR_RGB2BGR)
                    visual_path = folders['depth_colorized'] / ('{:09d}.png'.format(len(records['depth_colorized'])))
                    save_png(visual_path, visual)
                    records['depth_colorized'].append(dict(frame_number=number, timestamp_ms=ts, path=str(visual_path)))
    finally:
        if profile is not None:
            pipeline.stop()

    if not any(records.values()):
        raise RuntimeError('No frames found for requested stream(s): {}'.format(streams))
    manifest = dict(source=str(bag_path), selected_streams=streams, depth_scale_m_per_unit=depth_scale,
                    depth_intrinsics=depth_intrinsics, recorded_stream_fps=stream_fps,
                    frame_counts={k: len(v) for k, v in records.items()})
    (output_dir / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    for kind, rows in records.items():
        with (output_dir / (kind + '_timestamps.csv')).open('w', newline='') as file:
            writer = csv.DictWriter(file, fieldnames=['frame_number', 'timestamp_ms', 'path'])
            writer.writeheader()
            writer.writerows(rows)
    for kind in ('color', 'depth_colorized'):
        if kind in records and records[kind]:
            source_type = rs.stream.color if kind == 'color' else rs.stream.depth
            video_fps = fps or stream_fps.get(str(source_type)) or 30
            write_video(records[kind], output_dir / (kind + '.mp4'), video_fps,
                        width=width, height=height, aspect_ratio=aspect_ratio)
    print('Extraction complete: {}'.format(output_dir))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input_bag')
    parser.add_argument('input_metadata', nargs='?', help='Legacy argument (unused; streams detected from BAG)')
    parser.add_argument('--output', help='Output directory (default: BAG stem + _extracted)')
    parser.add_argument('--fps', type=float, help='Override output CFR frame rate')
    parser.add_argument('--streams', choices=['color', 'depth', 'both'], default='both',
                        help='Streams to extract (default: both available streams)')
    parser.add_argument('--width', type=int, help='MP4 output width (optional)')
    parser.add_argument('--height', type=int, help='MP4 output height (optional)')
    parser.add_argument('--aspect-ratio', choices=['true', 'false'],
                        help='Preserve original proportions (true: letterbox when both dimensions specified)')
    parser.add_argument('--timeout-ms', type=int, default=10000)
    parser.add_argument('--max-timeouts', type=int, default=3)
    args = parser.parse_args()
    if args.fps is not None and args.fps <= 0:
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
            aspect_ratio=None if args.aspect_ratio is None else args.aspect_ratio == 'true')
