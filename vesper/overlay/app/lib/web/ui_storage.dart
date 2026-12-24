import 'rpc.dart';

/// Stand-in for the flutter_secure_storage class. Browsers offer no secure
/// storage over plain HTTP, and these small UI flags belong to the Umbrel
/// anyway, so that every browser sees the same state.
class FlutterSecureStorage {
  const FlutterSecureStorage();

  Future<String?> read({required String key}) async =>
      await callRpc('ui_get', {'key': key}) as String?;

  Future<void> write({required String key, required String? value}) async {
    await callRpc('ui_set', {'key': key, 'value': value});
  }

  Future<void> delete({required String key}) => write(key: key, value: null);

  Future<Map<String, String>> readAll() async => const {};
}
