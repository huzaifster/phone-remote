"""
Prepares your Flutter project for: auto-discovery, background notifications and app lock.

Run ONCE (safe to run again), from anywhere:
    python setup_phone_app.py "C:\\path\\to\\phone_app"

Put icon.png and icon_foreground.png (made by the PC app's make_icons.py) in the
same folder as this script. They give the phone app its icon.

It changes:
  - the app name + icon (home screen label "Phone Remote")
  - AndroidManifest.xml      new permissions + the background service
  - app/build.gradle.kts     Java desugaring (needed by notifications) + minSdk 23
  - MainActivity.kt          fingerprint support + hides the app in the recent-apps preview
  - CameraStreamer.kt        (new) phone-as-webcam: camera + hardware H.264 encoder
    MainActivity.kt          also connects the camera code to the app
and installs the new Flutter packages. Originals are saved next to each file as *.bak
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

PERMISSIONS = [
    "android.permission.INTERNET",
    "android.permission.CAMERA",
    "android.permission.ACCESS_WIFI_STATE",
    "android.permission.CHANGE_WIFI_MULTICAST_STATE",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.FOREGROUND_SERVICE_DATA_SYNC",
    "android.permission.WAKE_LOCK",
    "android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS",
    "android.permission.USE_BIOMETRIC",
]

SERVICE_TAG = (
    '<service android:name="com.pravera.flutter_foreground_task.service.ForegroundService" '
    'android:foregroundServiceType="dataSync" android:exported="false" />'
)

PACKAGES = [
    "nsd",
    "flutter_foreground_task:^9.2.2",
    "flutter_local_notifications:^19.0.0",
    "local_auth:^2.3.0",
]


def backup(path: Path) -> None:
    bak = path.with_suffix(path.suffix + ".bak")
    if not bak.exists():
        shutil.copy2(path, bak)


def patch_manifest(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    original = text
    for perm in PERMISSIONS:
        if f'"{perm}"' not in text:
            text = text.replace(
                "<application", f'<uses-permission android:name="{perm}"/>\n    <application', 1
            )
    if "ForegroundService" not in text:
        match = re.search(r"<application\b[^>]*>", text, re.S)
        if not match:
            sys.exit("Could not find the <application> tag in AndroidManifest.xml")
        text = text[: match.end()] + "\n        " + SERVICE_TAG + text[match.end():]
    if text != original:
        backup(path)
        path.write_text(text, encoding="utf-8")
    print("  AndroidManifest.xml  OK")


def patch_gradle(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    original = text
    if "isCoreLibraryDesugaringEnabled" not in text:
        text, n = re.subn(r"(compileOptions\s*\{)", r"\1\n        isCoreLibraryDesugaringEnabled = true",
                          text, count=1)
        if n == 0:
            sys.exit("Could not find compileOptions in build.gradle.kts. Tell Claude what the file looks like.")
    if "coreLibraryDesugaring(" not in text:
        text += '\ndependencies {\n    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.4")\n}\n'
    text = re.sub(r"minSdk\s*=\s*flutter\.minSdkVersion", "minSdk = 23", text)
    if text != original:
        backup(path)
        path.write_text(text, encoding="utf-8")
    print("  build.gradle.kts     OK")


CAMERA_STREAMER_KT = r'''package __PACKAGE__

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.content.pm.ActivityInfo
import android.graphics.SurfaceTexture
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.util.Range
import android.view.Surface
import android.view.WindowManager

/**
 * Captures the camera as 1280x720 video, compresses it to H.264 with the phone's hardware
 * encoder and hands every compressed frame to [send] (always on the main thread).
 * The Flutter side forwards those frames to the PC over the secure connection.
 */
class CameraStreamer(
    private val activity: Activity,
    private val send: (Map<String, Any>) -> Unit,
) {
    private val main = Handler(Looper.getMainLooper())
    private var thread: HandlerThread? = null
    private var handler: Handler? = null
    private var camera: CameraDevice? = null
    private var session: CameraCaptureSession? = null
    private var codec: MediaCodec? = null
    private var inputSurface: Surface? = null
    private var characteristics: CameraCharacteristics? = null
    private var config: ByteArray? = null // the encoder's SPS/PPS header, repeated before key frames
    private var pendingDone: ((Map<String, Any>?, String?) -> Unit)? = null
    private var lastRotation = -1

    @Volatile private var running = false
    @Volatile private var stopped = false

    /** Starts the camera. [done] is called once, on the main thread: (info, null) or (null, error). */
    @SuppressLint("MissingPermission")
    fun start(width: Int, height: Int, fps: Int, done: (Map<String, Any>?, String?) -> Unit) {
        pendingDone = done
        try {
            val manager = activity.getSystemService(Context.CAMERA_SERVICE) as CameraManager
            val id = manager.cameraIdList.firstOrNull {
                manager.getCameraCharacteristics(it).get(CameraCharacteristics.LENS_FACING) ==
                    CameraCharacteristics.LENS_FACING_BACK
            } ?: manager.cameraIdList.firstOrNull()
            if (id == null) {
                answer(null, "No camera was found on this phone.")
                return
            }
            val chars = manager.getCameraCharacteristics(id)
            characteristics = chars
            val sizes = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                ?.getOutputSizes(SurfaceTexture::class.java)
            if (sizes == null || sizes.none { it.width == width && it.height == height }) {
                answer(null, "This phone's camera does not support ${width}x$height video.")
                return
            }
            val range = pickRange(chars, fps)
            val actualFps = range?.upper ?: 30

            val t = HandlerThread("PhoneRemoteCamera")
            t.start()
            thread = t
            val h = Handler(t.looper)
            handler = h

            // --- hardware H.264 encoder that the camera draws straight into ---
            val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height)
            format.setInteger(
                MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            format.setInteger(MediaFormat.KEY_BIT_RATE, 8_000_000)
            format.setInteger(MediaFormat.KEY_FRAME_RATE, actualFps)
            format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
            format.setInteger(
                MediaFormat.KEY_BITRATE_MODE, MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR)
            format.setInteger(MediaFormat.KEY_PRIORITY, 0) // real time
            // Baseline profile has no B-frames, so every frame can be sent the moment it is encoded
            format.setInteger(MediaFormat.KEY_PROFILE, MediaCodecInfo.CodecProfileLevel.AVCProfileBaseline)
            if (Build.VERSION.SDK_INT >= 29) format.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0)
            if (Build.VERSION.SDK_INT >= 30) {
                format.setInteger(MediaFormat.KEY_LATENCY, 1)
                format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1)
            }

            val enc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
            enc.setCallback(object : MediaCodec.Callback() {
                override fun onInputBufferAvailable(c: MediaCodec, index: Int) {}

                override fun onOutputBufferAvailable(c: MediaCodec, index: Int, info: MediaCodec.BufferInfo) {
                    try {
                        val buffer = c.getOutputBuffer(index)
                        if (buffer != null && info.size > 0 && running) {
                            buffer.position(info.offset)
                            buffer.limit(info.offset + info.size)
                            val bytes = ByteArray(info.size)
                            buffer.get(bytes)
                            if (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0) {
                                config = bytes
                            } else {
                                val key = info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME != 0
                                val header = config
                                val payload = if (key && header != null) header + bytes else bytes
                                main.post { if (running) send(mapOf("t" to "frame", "data" to payload)) }
                            }
                        }
                    } finally {
                        try {
                            c.releaseOutputBuffer(index, false)
                        } catch (e: Exception) {
                        }
                    }
                }

                override fun onError(c: MediaCodec, e: MediaCodec.CodecException) {
                    fail("The video encoder failed: ${e.message}")
                }

                override fun onOutputFormatChanged(c: MediaCodec, newFormat: MediaFormat) {}
            }, h)
            enc.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            val surface = enc.createInputSurface()
            enc.start()
            codec = enc
            inputSurface = surface

            // Landscape only, and keep the screen on while streaming
            activity.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
            activity.window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            running = true

            manager.openCamera(id, object : CameraDevice.StateCallback() {
                override fun onOpened(device: CameraDevice) {
                    camera = device
                    try {
                        device.createCaptureSession(
                            listOf(surface),
                            object : CameraCaptureSession.StateCallback() {
                                override fun onConfigured(s: CameraCaptureSession) {
                                    session = s
                                    try {
                                        val request = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD)
                                        request.addTarget(surface)
                                        if (range != null) {
                                            request.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, range)
                                        }
                                        request.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO)
                                        s.setRepeatingRequest(request.build(), null, handler)
                                        answer(mapOf("width" to width, "height" to height, "fps" to actualFps), null)
                                        main.post { startRotationWatch() }
                                    } catch (e: Exception) {
                                        fail("The camera could not start: ${e.message}")
                                    }
                                }

                                override fun onConfigureFailed(s: CameraCaptureSession) {
                                    fail("The camera could not be set up for 1280x720 video.")
                                }
                            },
                            handler,
                        )
                    } catch (e: Exception) {
                        fail("The camera could not start: ${e.message}")
                    }
                }

                override fun onDisconnected(device: CameraDevice) {
                    fail("The camera was disconnected. Another app may be using it.")
                }

                override fun onError(device: CameraDevice, error: Int) {
                    fail("The camera reported an error (code $error).")
                }
            }, h)
        } catch (e: SecurityException) {
            fail("Camera permission was denied.")
        } catch (e: Exception) {
            fail("The camera could not be started: ${e.message}")
        }
    }

    /** Asks the encoder for a full picture, so the PC can start (or resume) decoding. */
    fun requestKeyFrame() {
        try {
            val params = Bundle()
            params.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0)
            codec?.setParameters(params)
        } catch (e: Exception) {
        }
    }

    /** Stops everything and gives the screen orientation back. Safe to call more than once. */
    fun stop() {
        main.removeCallbacks(rotationTick)
        val wasStopped = stopped
        stopped = true
        running = false
        answer(null, "The camera was stopped before it finished starting.")
        if (wasStopped) return
        try { session?.close() } catch (e: Exception) {}
        try { camera?.close() } catch (e: Exception) {}
        try { codec?.stop() } catch (e: Exception) {}
        try { codec?.release() } catch (e: Exception) {}
        try { inputSurface?.release() } catch (e: Exception) {}
        try { thread?.quitSafely() } catch (e: Exception) {}
        session = null
        camera = null
        codec = null
        inputSurface = null
        thread = null
        handler = null
        config = null
        activity.window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        activity.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
    }

    // ---------- helpers ----------
    @Synchronized
    private fun answer(info: Map<String, Any>?, error: String?) {
        val callback = pendingDone ?: return
        pendingDone = null
        main.post { callback(info, error) }
    }

    /** Reports a problem to the app (or to the pending start call) and shuts everything down. */
    private fun fail(text: String) {
        if (stopped) return
        if (pendingDone != null) {
            answer(null, text)
        } else {
            main.post { if (!stopped) send(mapOf("t" to "error", "message" to text)) }
        }
        main.post { stop() }
    }

    /** The frame rate range closest to a steady [fps]; null if the camera lists none. */
    private fun pickRange(chars: CameraCharacteristics, fps: Int): Range<Int>? {
        val ranges = chars.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES) ?: return null
        val exact = ranges.filter { it.upper == fps }.maxByOrNull { it.lower }
        if (exact != null) return exact
        return ranges.filter { it.upper < fps }.maxWithOrNull(compareBy<Range<Int>>({ it.upper }, { it.lower }))
    }

    /** How many degrees (0 or 180 in landscape) the picture must be turned to appear upright. */
    private fun currentRotation(): Int {
        val chars = characteristics ?: return 0
        @Suppress("DEPRECATION")
        val display = when (activity.windowManager.defaultDisplay.rotation) {
            Surface.ROTATION_90 -> 90
            Surface.ROTATION_180 -> 180
            Surface.ROTATION_270 -> 270
            else -> 0
        }
        val sensor = chars.get(CameraCharacteristics.SENSOR_ORIENTATION) ?: 90
        val front = chars.get(CameraCharacteristics.LENS_FACING) == CameraCharacteristics.LENS_FACING_FRONT
        return if (front) (sensor + display) % 360 else (sensor - display + 360) % 360
    }

    // Tells the app when the phone is turned the other way round (upside-down picture)
    private val rotationTick = object : Runnable {
        override fun run() {
            if (!running) return
            val degrees = currentRotation()
            if ((degrees == 0 || degrees == 180) && degrees != lastRotation) {
                lastRotation = degrees
                send(mapOf("t" to "rotation", "deg" to degrees))
            }
            main.postDelayed(this, 500)
        }
    }

    private fun startRotationWatch() {
        lastRotation = -1
        main.removeCallbacks(rotationTick)
        main.post(rotationTick)
    }
}
'''

MAIN_ACTIVITY_KT = r'''package __PACKAGE__

import android.Manifest
import android.content.pm.PackageManager
import android.os.Bundle
import android.view.WindowManager
import io.flutter.embedding.android.FlutterFragmentActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterFragmentActivity() {
    private var streamer: CameraStreamer? = null
    private var events: EventChannel.EventSink? = null
    private var pendingStart: Pair<MethodCall, MethodChannel.Result>? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Hides the app in the recent-apps preview and blocks screenshots of it.
        // Delete the next 4 lines if you want to be able to screenshot the app.
        window.setFlags(
            WindowManager.LayoutParams.FLAG_SECURE,
            WindowManager.LayoutParams.FLAG_SECURE
        )
    }

    // Phone-as-webcam: the Flutter screen talks to CameraStreamer through these two channels.
    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        val messenger = flutterEngine.dartExecutor.binaryMessenger

        EventChannel(messenger, "phone_remote/camera_events").setStreamHandler(
            object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, sink: EventChannel.EventSink?) {
                    events = sink
                }

                override fun onCancel(arguments: Any?) {
                    events = null
                }
            }
        )

        MethodChannel(messenger, "phone_remote/camera").setMethodCallHandler { call, result ->
            when (call.method) {
                "start" -> startCamera(call, result)
                "stop" -> {
                    streamer?.stop()
                    streamer = null
                    result.success(null)
                }
                "keyframe" -> {
                    streamer?.requestKeyFrame()
                    result.success(null)
                }
                else -> result.notImplemented()
            }
        }
    }

    private fun startCamera(call: MethodCall, result: MethodChannel.Result) {
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            pendingStart = Pair(call, result)
            requestPermissions(arrayOf(Manifest.permission.CAMERA), CAMERA_REQUEST)
            return
        }
        val width = call.argument<Int>("width") ?: 1280
        val height = call.argument<Int>("height") ?: 720
        val fps = call.argument<Int>("fps") ?: 60
        streamer?.stop()
        val s = CameraStreamer(this) { event -> events?.success(event) }
        streamer = s
        s.start(width, height, fps) { info, error ->
            if (error != null) result.error("camera", error, null) else result.success(info)
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != CAMERA_REQUEST) return
        val pending = pendingStart ?: return
        pendingStart = null
        if (grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
            startCamera(pending.first, pending.second)
        } else {
            pending.second.error(
                "permission",
                "Camera permission was denied. Allow it in your phone's Settings > Apps > Phone Remote > Permissions.",
                null
            )
        }
    }

    override fun onDestroy() {
        streamer?.stop()
        streamer = null
        super.onDestroy()
    }

    companion object {
        private const val CAMERA_REQUEST = 4711
    }
}
'''


def patch_main_activity(root: Path) -> None:
    files = list((root / "android/app/src/main").rglob("MainActivity.kt"))
    if not files:
        print("  MainActivity.kt      not found (skipped: fingerprint and webcam will not work)")
        return
    path = files[0]
    old = path.read_text(encoding="utf-8")
    match = re.search(r"^package\s+([\w.]+)", old, re.M)
    if not match:
        sys.exit("Could not read the package name from MainActivity.kt")
    pkg = match.group(1)
    # the webcam code always matches the current version of this script
    path.with_name("CameraStreamer.kt").write_text(
        CAMERA_STREAMER_KT.replace("__PACKAGE__", pkg), encoding="utf-8")
    if "CameraStreamer" in old and "FlutterFragmentActivity" in old:
        print("  MainActivity.kt      already done")
        return
    backup(path)
    path.write_text(MAIN_ACTIVITY_KT.replace("__PACKAGE__", pkg), encoding="utf-8")
    print("  MainActivity.kt      OK")


APP_LABEL = "Phone Remote"

ICON_CONFIG = """
flutter_launcher_icons:
  android: true
  ios: true
  image_path: "assets/icon.png"
  adaptive_icon_background: "#161A33"
  adaptive_icon_foreground: "assets/icon_foreground.png"
  remove_alpha_ios: true
"""


def patch_label(root: Path, manifest: Path) -> None:
    text = manifest.read_text(encoding="utf-8")
    new = re.sub(r'(<application\b[^>]*?android:label=")[^"]*(")', rf"\g<1>{APP_LABEL}\g<2>", text, count=1, flags=re.S)
    if new != text:
        backup(manifest)
        manifest.write_text(new, encoding="utf-8")
    plist = root / "ios/Runner/Info.plist"
    if plist.exists():
        t = plist.read_text(encoding="utf-8")
        t2 = re.sub(r"(<key>CFBundleDisplayName</key>\s*<string>)[^<]*(</string>)", rf"\g<1>{APP_LABEL}\g<2>", t)
        if t2 != t:
            backup(plist)
            plist.write_text(t2, encoding="utf-8")
    print("  App name             OK")


def setup_icons(root: Path) -> None:
    here = Path(__file__).resolve().parent
    assets = root / "assets"
    assets.mkdir(exist_ok=True)
    for name in ("icon.png", "icon_foreground.png"):
        src = here / name
        if not src.exists():
            print(f"  Icons                skipped ({name} not next to this script)")
            return
        shutil.copy2(src, assets / name)
    pubspec = root / "pubspec.yaml"
    text = pubspec.read_text(encoding="utf-8")
    if "flutter_launcher_icons:" not in text:
        backup(pubspec)
        pubspec.write_text(text.rstrip() + "\n" + ICON_CONFIG, encoding="utf-8")
    subprocess.run(["flutter", "pub", "add", "--dev", "flutter_launcher_icons"], cwd=root, shell=True)
    subprocess.run(["flutter", "pub", "get"], cwd=root, shell=True)
    result = subprocess.run(["dart", "run", "flutter_launcher_icons"], cwd=root, shell=True)
    print("  Icons                " + ("OK" if result.returncode == 0 else "FAILED (read the error above)"))


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    root = Path(sys.argv[1])
    manifest = root / "android/app/src/main/AndroidManifest.xml"
    gradle = root / "android/app/build.gradle.kts"
    if not manifest.exists() or not gradle.exists():
        sys.exit(
            "This doesn't look like your Flutter project folder.\n"
            "It should contain android\\app\\build.gradle.kts. Check the path."
        )
    print("Updating Android settings...")
    patch_manifest(manifest)
    patch_gradle(gradle)
    patch_main_activity(root)
    patch_label(root, manifest)

    print("\nInstalling Flutter packages (this can take a minute)...")
    result = subprocess.run(["flutter", "pub", "add", *PACKAGES], cwd=root, shell=True)
    if result.returncode != 0:
        sys.exit("\n'flutter pub add' failed. Scroll up to read the error.")
    print("\nSetting up the app icon...")
    setup_icons(root)

    print("\nAll set. Now run:  flutter run -d <your phone id>")


if __name__ == "__main__":
    main()
