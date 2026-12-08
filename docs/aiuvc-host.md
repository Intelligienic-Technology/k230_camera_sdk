# K230 host preview and detection decoder

The preview shows live MJPEG video with boxes drawn from the AI metadata embedded in each displayed JPEG. The same Python decoder works on Windows and Linux. For a saved JPEG or a capture callback, use the decoder directly.

## Open the preview

Fresh Debian and Ubuntu camera images start the AIUVC service automatically at boot. Connect the board's USB data port to the host and close applications using the camera. For older images or a disabled service, see [Configure and start AIUVC](project-guide.md#configure-and-start-aiuvc).

| Host | Portable archive | After extracting the whole archive |
| --- | --- | --- |
| Windows 11 x64 | `K230-Camera-Preview-v<APP_VERSION>-windows-x64.zip` | Open the extracted `K230-Camera-Preview` folder and double-click `K230-Camera-Preview.exe`. Allow desktop apps to access the camera in Windows camera privacy settings. |
| Ubuntu 24.04 Desktop x86-64 | `K230-Camera-Preview-v<APP_VERSION>-ubuntu24.04-x86_64.tar.gz` | Extract the archive on a local executable filesystem, open the `K230-Camera-Preview` folder, and double-click `K230-Camera-Preview`. |

Keep the launcher and its supporting files together. Both portable distributions include the Python runtime, display libraries, and FFmpeg. Build instructions and native prerequisites are in the [portable packaging guide](aiuvc-host-packaging.md).

On Ubuntu, the logged-in desktop user needs read/write access to the camera video node. Check `ls -l /dev/video*` and the desktop session’s device permissions if discovery or controls fail. Where access is managed by the `video` group, an administrator can add the account with `sudo usermod -aG video "$USER"`; log out and back in before launching the preview.

The app opens a single compatible camera automatically. With multiple cameras, select one in the device picker. **Find cameras** refreshes enumeration. Video and settings refer to the selected unit. After a disconnect, select again if the app cannot identify the original camera. Older cameras with embedded metadata support preview and host boxes. The camera settings panel requires firmware with the [AIUVC USB extension](aiuvc-usb.md).

Pick **Resolution** and **FPS** below the camera picker. The app lists the camera's MJPEG modes and updates the FPS list after a resolution change. A selection restarts preview immediately. If opening the new mode fails, the app tries the last working mode. These choices apply to this preview session. **Save to camera** persists the AI settings.

**About / Versions** shows the preview app and decoder SDK versions, along with the camera firmware, USB protocol, and configuration schema versions when reported by the camera.

## View the preview log

Click **Show log** to see recent diagnostics and the current log file path. Logging continues while the panel is closed. Diagnostics include camera connection and capture changes, settings operations, errors, and received and displayed FPS.

Enable **Log AI results** to record detections for this app session. Each new inference result observed in the displayed preview appears once, including valid results with zero detections. The file includes the model, frame IDs, class IDs, confidence values from 0 to 1, and boxes in output pixels. The file contains no JPEGs. The checkbox starts off each time you launch the app.

The portable app writes JSON Lines with UTC timestamps to a `log/` folder beside the launcher. If the launcher folder is unwritable, the log panel shows a warning and continues to display recent events. Each launch has its own file. A file rotates around 5 MiB, keeping up to three backups for that session. You can delete log files from earlier sessions when you no longer need them.

When running from Python source, the log directory is `%LOCALAPPDATA%\K230-Camera-Preview\logs` on Windows or `${XDG_STATE_HOME:-$HOME/.local/state}/k230-camera-preview/logs` on Ubuntu.

## Run the live detection test

1. Select a model and enable **AI enabled**, **Embed detection metadata**, and **All classes**. Turn **Camera overlay** off. Click **Apply** if the settings changed.
2. Point the camera at a person. Wait for the status line to show **AI valid**, at least one detection, and **board boxes off**. A valid frame can contain zero detections when nothing matches.
3. Toggle **Show host boxes**. With it enabled, a cyan box should follow the person and show the class name and confidence. With it disabled, the same live view should show no box. This confirms the host decoded the metadata and placed the box at the right coordinates. To compare layers, enable **Camera overlay** and click **Apply** again.
4. To retain the applied settings after a reboot, click **Save to camera**. Apply alone changes the current session. A model change can briefly interrupt preview. If it fails, check the error and the settings read back after rollback. The app enables **Save to camera** once the camera confirms the active settings. If confirmation stays unavailable, click **Apply** to retry the displayed settings or choose another model.

Turning off **Embed detection metadata** leaves video and camera settings available. Enable it again and click **Apply** to restore host boxes. Model and class choices come from the camera. On older firmware the preview includes COCO labels for a matching label set and displays numeric class IDs for other sets.

Enter **Confidence threshold (%)** from 0.0 to 100.0. For example, enter `35.0` for a 35% threshold.

To check mode switching, edit the threshold without clicking **Apply**. Change **Resolution**, then choose another **FPS** if the new resolution offers more than one. Verify that video resumes at each selected mode, FPS reporting restarts, and the unsaved threshold is still in the entry. Apply and save it if you want to check persistence after reboot. Open **About / Versions** to record the app, SDK, and camera versions for the test.

On Windows and Ubuntu, check the first switch from 1280×720 to 1920×1080 at 30 FPS after a fresh launch. The log should show a `capture_stop` for 720p with `method` set to `graceful`, then `capture_ready` for 1080p. `method: forced` means FFmpeg needed to be killed during shutdown. If the new mode cannot start, the preview attempts to restore the last working mode.

## Use the Python source

Run the following commands from the repository root. For Ubuntu source preview, install the desktop dependencies and start the application:

```sh
sudo apt install python3 python3-tk python3-pil.imagetk ffmpeg
python3 tools/aiuvc-preview.py
```

For Windows source preview, use x64 Python 3.10 or newer with Tcl/Tk, install Pillow with `py -3 -m pip install Pillow`, and put a DirectShow-enabled FFmpeg on PATH. Windows USB settings also require `aiuvc-xu.exe` on PATH or beside `tools/aiuvc_preview/devices.py`. Use the helper from the Windows bundle or compile it as described in the [packaging guide](aiuvc-host-packaging.md). Launch with:

```powershell
py -3 tools/aiuvc-preview.py
```

The preferred capture mode is 1280×720 at 30 FPS. Use `--size 1920x1080 --fps 30` to request a different initial mode, or `--ffmpeg PATH` to select a specific executable. When the preferred mode is unavailable, the app selects the nearest advertised mode. Run `python3 tools/aiuvc-preview.py --version` to print the app version.

### Decode one JPEG

Copy `examples/aiuvc_metadata.py` from the portable archive into your application and import it directly. The exported decoder carries the SDK version and needs only Python's standard library. In a source checkout, the decoder lives under `tools/` and reads its version from the SDK's root `VERSION`.

```python
from aiuvc_metadata import decode_frame

def print_detections(jpeg_bytes):
    record = decode_frame(jpeg_bytes)
    if record is None:
        print("Frame has no embedded metadata")
        return
    print(record["frame_id"], record["status"])
    for box in record["detections"]:
        print(box["class_id"], box["confidence"], box["bbox"])
```

Pass the original compressed JPEG. Re-encoding can remove its APP15 segment. Coordinates are output pixels in `[left, top, right, bottom)` order. Malformed JPEGs and invalid AI metadata raise `ValueError`. `status == "valid"` with an empty list means inference completed with no detections. When `reused` is true, `source_frame_id` identifies the frame used for inference. See the [version 1 fields](project-guide.md#read-embedded-metadata-on-linux).

Capture a single JPEG with the preview closed. On Linux, identify the camera node with `v4l2-ctl --list-devices`. On Windows, run `ffmpeg -list_devices true -f dshow -i dummy` and copy the camera's complete alternative name, including the leading `@`. The capture commands give the camera three seconds to start before writing the JPEG.

```sh
ffmpeg -f v4l2 -input_format mjpeg -video_size 1280x720 -framerate 30 -i /dev/videoN -ss 3 -frames:v 1 -c:v copy -f mjpeg frame.jpg
python3 tools/aiuvc-decode-example.py frame.jpg
```

```powershell
$camera = 'video=<paste the full alternative name here, starting with @>'
ffmpeg -f dshow -vcodec mjpeg -video_size 1280x720 -framerate 30 -i $camera -ss 3 -frames:v 1 -c:v copy -f mjpeg frame.jpg
py -3 tools/aiuvc-decode-example.py frame.jpg
```

For a concatenated MJPEG capture, `iter_metadata(binary_stream)` yields one record or `None` for every frame. The existing `tools/aiuvc-metadata.py` command emits one JSON line per annotated frame.
Both decoder scripts support `--version`.

## Measure FPS

Record the OS, camera firmware, mode, **received FPS**, and **displayed FPS** after startup. Received counts JPEGs that arrive at the application. Displayed counts images drawn in the preview. The preview retains the newest waiting frame when drawing falls behind. A reused AI result can appear on multiple frames, so neither number measures inference FPS.

For a capture-only comparison, close the preview and repeat at the same size and frame rate with FFmpeg stream copy:

```sh
ffmpeg -benchmark -f v4l2 -input_format mjpeg -video_size 1280x720 -framerate 30 -i /dev/video0 -frames:v 300 -c:v copy -f null -
```

```powershell
ffmpeg -benchmark -f dshow -vcodec mjpeg -video_size 1280x720 -framerate 30 -i $camera -frames:v 300 -c:v copy -f null -
```

Use the final frame count and elapsed wall time to report delivered FPS. For offline decoder throughput, repeat the same capture command with `-f mjpeg capture.mjpg` in place of `-f null -`. From the repository root run:

```sh
python3 -c "import sys,time; sys.path.insert(0,'tools'); from aiuvc_metadata import iter_metadata; f=open('capture.mjpg','rb'); t=time.perf_counter(); n=sum(1 for _ in iter_metadata(f)); print(n,'frames,',round(n/(time.perf_counter()-t),1),'frames/s'); f.close()"
```

Use `py -3` in place of `python3` on Windows. Offline replay measures file reads and metadata parsing without USB capture, pixel decoding, or GUI rendering.
