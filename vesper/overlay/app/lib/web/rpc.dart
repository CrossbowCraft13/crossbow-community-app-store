import 'dart:convert';
import 'dart:js_interop';

@JS('vesper.rpc')
external JSPromise<JSString> _rpc(String name, String body);

/// Calls a core function on the Umbrel. See vesper_server/src/engine.rs.
Future<dynamic> callRpc(
  String name, [
  Map<String, dynamic> args = const {},
]) async {
  final text = (await _rpc(name, jsonEncode(args)).toDart).toDart;
  final reply = jsonDecode(text) as Map<String, dynamic>;
  final error = reply['error'];
  if (error != null) {
    throw Exception(error);
  }
  return reply['result'];
}

String encodeBytes(List<int> bytes) => base64Encode(bytes);
