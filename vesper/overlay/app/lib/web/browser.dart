import 'dart:js_interop';

@JS('vesper.pickImage')
external JSPromise<JSString?> _pickImage();

@JS('vesper.paste')
external JSPromise<JSString?> _paste(String kind);

/// Lets the user choose a picture; returns it as a data URL.
Future<String?> pickImage() async => (await _pickImage().toDart)?.toDart;

/// Browsers only expose the clipboard directly on HTTPS, which umbrel.local is
/// not, so these fall back to a small "press Ctrl+V here" dialog.
Future<String?> pasteText() async => (await _paste('text').toDart)?.toDart;
Future<String?> pasteImage() async => (await _paste('image').toDart)?.toDart;
