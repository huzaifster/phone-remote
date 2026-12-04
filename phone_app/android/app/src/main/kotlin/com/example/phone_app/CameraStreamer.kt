package com.example.phone_app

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
