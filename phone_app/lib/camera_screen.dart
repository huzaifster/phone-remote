// Phone as a webcam: the phone's camera is sent to the PC, which shows it as a normal camera.
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

import 'secure_connection.dart';

class CameraScreen extends StatefulWidget {
  final Connection conn;
  const CameraScreen({super.key, required this.conn});

  @override
  State<CameraScreen> createState() => _CameraScreenState();
}

class _CameraScreenState extends State<CameraScreen> {
  static const _method = MethodChannel('phone_remote/camera');
  static const _events = EventChannel('phone_remote/camera_events');

  StreamSubscription? _eventSub;
  StreamSubscription? _pcSub;
  Completer<String?>? _pcReply; // null = the PC accepted, text = why it refused
  bool _streaming = false;
  bool _stopped = false; // the camera has been shut down
  int _rotation = 0; // 0 or 180, tells the PC if the picture is upside down
  int _fps = 60;
  bool _mirror = false; // flip the picture left-to-right on the PC
  static const _storage = FlutterSecureStorage();
  static const _mirrorKey = 'camera_mirror';
  String _status = 'Starting the camera...';
  String? _error;

  @override
  void initState() {
    super.initState();
    _begin();
  }

  Future<void> _begin() async {
    try {
      _mirror = (await _storage.read(key: _mirrorKey)) == '1'; // remember the last choice
    } catch (_) {}
    if (_stopped) return;
    _eventSub = _events.receiveBroadcastStream().listen(_onEvent, onError: (_) {});
    _pcSub = widget.conn.stream.listen(
      _onPcMessage,
      onDone: () => _fail('The connection to your PC ended.'),
    );
    try {
      // 1. Start the phone's camera (asks for permission the first time)
      final info = await _method.invokeMapMethod<String, dynamic>(
          'start', {'width': 1280, 'height': 720, 'fps': 60});
      if (_stopped) return;
      _fps = (info?['fps'] as int?) ?? 60;
      if (mounted) setState(() => _status = 'Connecting to your PC...');

      // 2. Ask the PC to open its virtual camera
      _pcReply = Completer<String?>();
      widget.conn.send({
        'type': 'camera_start',
        'width': 1280,
        'height': 720,
        'fps': _fps,
        'rotation': _rotation,
        'mirror': _mirror,
      });
      final problem = await _pcReply!.future.timeout(const Duration(seconds: 20));
      if (_stopped) return;
      if (problem != null) {
        _fail(problem);
        return;
      }

      // 3. Go live. A fresh full picture lets the PC start decoding straight away.
      _streaming = true;
      widget.conn.send({'type': 'camera_rotation', 'degrees': _rotation});
      await _method.invokeMethod('keyframe');
      if (mounted) {
        setState(() => _status = _fps >= 60
            ? 'Live: 1280x720 at 60 fps'
            : 'Live: 1280x720 at $_fps fps (this camera cannot do 60)');
      }
    } on PlatformException catch (e) {
      _fail(e.message ?? 'The camera could not be started.');
    } on TimeoutException {
      _fail("Your PC didn't answer in time. Check that Phone Remote is running on it.");
    } catch (e) {
      _fail('The camera could not be started: $e');
    }
  }

  void _setMirror(bool on) {
    setState(() => _mirror = on);
    if (_streaming) widget.conn.send({'type': 'camera_mirror', 'on': on});
    _storage.write(key: _mirrorKey, value: on ? '1' : '0').catchError((_) {});
  }

  void _onEvent(dynamic e) {
    if (e is! Map) return;
    switch (e['t']) {
      case 'frame':
        if (_streaming && !_stopped) {
          widget.conn.channel.sink.add(e['data'] as Uint8List);
        }
        break;
      case 'rotation':
        _rotation = e['deg'] as int;
        if (_streaming) widget.conn.send({'type': 'camera_rotation', 'degrees': _rotation});
        break;
      case 'error':
        _fail((e['message'] as String?) ?? 'The camera stopped unexpectedly.');
        break;
    }
  }

  void _onPcMessage(dynamic data) {
    if (data is! String) return;
    Map<String, dynamic> msg;
    try {
      msg = jsonDecode(data) as Map<String, dynamic>;
    } catch (_) {
      return;
    }
    switch (msg['type']) {
      case 'camera_ready':
        final reply = _pcReply;
        if (reply != null && !reply.isCompleted) reply.complete(null);
        break;
      case 'camera_error':
        final text = (msg['message'] as String?) ?? 'The PC could not start the camera.';
        final reply = _pcReply;
        if (reply != null && !reply.isCompleted) {
          reply.complete(text);
        } else {
          _fail(text);
        }
        break;
      case 'camera_keyframe':
        if (_streaming) _method.invokeMethod('keyframe');
        break;
    }
  }

  /// Shuts the camera down (on the phone and on the PC). Safe to call more than once.
  void _shutdown() {
    if (_stopped) return;
    _stopped = true;
    _streaming = false;
    try {
      widget.conn.send({'type': 'camera_stop'});
    } catch (_) {}
    _method.invokeMethod('stop').catchError((_) {});
  }

  void _fail(String text) {
    if (_stopped) return;
    _shutdown();
    if (mounted) setState(() => _error = text);
  }

  @override
  void dispose() {
    _shutdown();
    _eventSub?.cancel();
    _pcSub?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final failed = _error != null;
    return Scaffold(
      appBar: AppBar(title: const Text('Phone webcam')),
      body: Center(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(failed ? Icons.videocam_off : Icons.videocam, size: 64),
              const SizedBox(height: 16),
              Text(
                failed ? _error! : _status,
                textAlign: TextAlign.center,
                style: Theme.of(context).textTheme.titleMedium,
              ),
              if (!failed && _streaming) ...[
                const SizedBox(height: 12),
                const Text(
                  'On your PC, choose "OBS Virtual Camera" as the camera in Zoom, Teams, '
                  'your browser or any other app.\n\n'
                  'Keep this screen open, and keep the phone plugged in for long calls.',
                  textAlign: TextAlign.center,
                ),
              ],
              if (!failed) ...[
                const SizedBox(height: 12),
                SwitchListTile(
                  secondary: const Icon(Icons.flip),
                  title: const Text('Mirror video'),
                  subtitle: const Text('Flips the picture left to right on your PC'),
                  value: _mirror,
                  onChanged: _setMirror,
                ),
              ],
              const SizedBox(height: 24),
              FilledButton.icon(
                onPressed: () => Navigator.of(context).maybePop(),
                icon: Icon(failed ? Icons.close : Icons.stop),
                label: Text(failed ? 'Close' : 'Stop camera'),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
