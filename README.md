# RealSenseDepth

## Accompanying Guides and Documentation

**Make sure to read these before proceeding further!**

1. [Camera Descriptions](./docs/realsense/about_cameras.md)
2. [RealSense Viewer - Recording Streams (Optional)](./docs/realsense/realsense-viewer.md)
3. Python Setup
    - [Windows](./docs/setup/windows.md)
    - [Mac OSX](./docs/setup/osx.md)
    - [Linux](./docs/setup/linux.md)
    


## Core Scripts

### Reading `.bag` Metadata

Run this script to understand what streams were active in a `.bag` file and their parameters.

<details>
<summary><strong>Related Scripts:</strong></summary>

- **`src/bag_metadata.py`**
</details>

<details>
<summary><strong>How to Use:</strong></summary>

```bash
python src/bag_metadata.py <PATH/TO/.bag> -o
```

- `<PATH/TO/.bag>`: A local path to the `.bag` data you want to read.
- `-o`: Output the metadata as a JSON file, with the same filename and same location as the provided `.bag` file.
</details>

<details>
<summary><strong>Example Output:</strong></summary>

```
Streams found:
- TYPE: stream.depth             RES: 1280x720 @ 30 FPS          FORMAT: format.z16
- TYPE: stream.color             RES: 1280x720 @ 30 FPS          FORMAT: format.rgb8
Metadata outputted to `samples_ignore/capstone\20251116_155458.json`
```
</details>

---

### Recording `.bag` via Python

<details>
<summary><strong>Related Scripts:</strong></summary>

- **`src/record.py`**
</details>

<details>
<summary><strong>How to Use:</strong></summary>

This operation assumes that you are recording with only ONE device.

1. You must have a `.json` file that contains the metadata for the streams you want to record. For example, if you wanted to stream both depth and RGB (as BGR8), then you might have some file like this `example_meta.json`:

    ```json
    [
        {
            "type": "stream.color",
            "format": "format.bgr8",
            "width": 1280,
            "height": 720,
            "fps": 30
        },
        {
            "type": "stream.depth",
            "format": "format.z16",
            "width": 1280,
            "height": 720,
            "fps": 30
        }
    ]
    ```

2. Call the following script, which expects your bag file and an output filename

    ```bash
    python src/record.py <PATH/TO/.json> <PATH/TO/.bag>
    ```

    So for our `example_meta.json`, we might want to do this, which outputs the recording into `python_recording.bag`:

    ```bash
    python src/record.py ./example_meta.json ./python_recording.bag
    ```

</details>

<details>
<summary><strong>Expected Output:</strong></summary>

If successfully configured, you should see a `.bag` file outputted. You can preview this bag with the next set of instructions below.

</details>

---

### Previewing `.bag` File

<details>
<summary><strong>Related Scripts:</strong></summary>

- **`src/bag_metadata.py`**
- **`src/preview_bag.py`**
</details>

<details>
<summary><strong>How to Use:</strong></summary>

You must first run `bag_metadata.py` to output the stream metadata as a JSON file
```bash
python src/bag_metadata.py <PATH/TO/.bag> -o
```

Then, you can run `preview_bag.py` to preview the bag data itself
```bash
python src/preview_bag.py <PATH/TO/.bag> <PATH/TO/.json> -rp
```

- `<PATH/TO/.bag>`: A local path to the `.bag` data you want to read.
- `<PATH/TO/.json>`: A local path to the `json` data that contains meta info about your `.bag` file
- `-rp`: When previewing the bag data, do you want the streams to repeat in a loop?
</details>

<details>
<summary><strong>Expected Output:</strong></summary>

- You will see an OpenCV window pop up showing the frames. The frames are aligned in script. 
- However, this doesn't mean that you'll see ALL frames, as the stream may skip frames sometimes. 
- You can close the window by pressing the "Escape" key on your keyboard while the preview window is selected.
- This script does NOT produce a video for you. For that, look at the next script
</details>

---

### Extracting RealSense recordings

<details>
<summary><strong>Related Scripts:</strong></summary>

- **`extract.py`**
</details>

<details>
<summary><strong>How to Use:</strong></summary>

Run `extract.py` with the following properties:

```bash
# Template Command
python extract.py <PATH/TO/.bag>
```

Additional flags are:

- `--output OUTPUT`: Output directory (default: BAG stem + _extracted)
- `--fps FPS`: Set the nominal encoder frame rate (recorded timestamps determine playback timing)
- `--streams {all,color,depth,both,infrared,confidence,accel,gyro,motion}`: Streams to extract (default: all recorded streams)
- `--no-videos`: Extract raw data only, skipping derived videos and colorized depth images.
- `--width WIDTH`: MP4 output width (optional)
- `--height HEIGHT`: MP4 output height (optional)
- `--aspect-ratio {true,false}`: Preserve original proportions (true: letterbox when both dimensions specified)
- `--timeout-ms TIMEOUT_MS`
- `--max-timeouts MAX_TIMEOUTS`

</details>

<details>
<summary><strong>Expected Output:</strong></summary>

A new or empty output directory is required. Available streams are detected from the recording, for both LiDAR and RGB+D cameras.

- `color/`, `depth_raw/`, `infrared/`, `confidence/`: Native recorded images, with indexed names for additional streams (e.g. `infrared_1/`, `infrared_2/`). Depth PNGs retain 16-bit depth values. Packed formats are preserved as NumPy arrays and MJPEG frames as JPEG files.
- `*_timestamps.csv`: Original SDK frame numbers, timestamps in milliseconds, timestamp domains and image paths for each image stream.
- `accelerometer.csv`, `gyroscope.csv`: Original frame numbers, timestamps, timestamp domains and XYZ samples in m/sÂ² and rad/s respectively, when recorded.
- `manifest.json`: Stream profiles, intrinsics, depth scale, extracted frame counts and verification against the bag index when available.
- `derived/`: Optional color MP4, colorized depth PNGs, timestamp CSV and depth MP4. MP4s use variable frame rates via PyAV, preserving one frame per recorded image and original relative timestamps at microsecond resolution. Encoded timestamps are checked against the source. If timestamps collide or go backward, video generation reports an error and the raw images and timestamps remain available. The manifest records the original start timestamp, clock domain and estimated display duration of the last frame. Raw streams are saved independently at their recorded sample rates.
</details>

Use the maintained root `extract.py` for research exports. Historical scripts in `src/deprecated`, `src/debug` and `OldScripts` may repeat frames or use synchronized playback and are archival utilities.
