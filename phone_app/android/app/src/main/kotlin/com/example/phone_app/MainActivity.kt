package com.example.phone_app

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
