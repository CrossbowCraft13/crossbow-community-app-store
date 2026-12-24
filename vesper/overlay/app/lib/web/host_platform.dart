import 'package:flutter/foundation.dart' show TargetPlatform;

/// The UI runs in a browser but controls the Umbrel, and it uses Vesper's
/// desktop layout and desktop features. These names shadow the ones from
/// `dart:io` and `foundation.dart`, which would describe the browser instead.
class Platform {
  static const bool isWindows = true;
  static const bool isAndroid = false;
  static const bool isMacOS = false;
}

const bool kIsWeb = false;
const TargetPlatform defaultTargetPlatform = TargetPlatform.windows;
