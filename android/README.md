# TAMS Mobile for Android

TAMS Mobile 1.2.0 is a native companion for the TAMS v5 desktop application and relay. The app targets Android 16 (API 36) and runs on Android 8.0 (API 26) or newer.

## Build and install

Install a 64-bit JDK 17 and Android SDK Platform 36, Android SDK Build-Tools 35.0.0, and Android SDK Platform-Tools. Set `JAVA_HOME` to the JDK and `ANDROID_HOME` to the SDK, or set `sdk.dir` in the ignored `android/local.properties`. Accept the Android SDK licenses. The first build needs access to the Gradle distribution, Google Maven, and Maven Central. The wrapper pins Gradle 8.13.

From `android/` on Windows, with ADB on your PATH:

```powershell
.\gradlew.bat testDebugUnitTest assembleDebug
adb devices
adb install -r .\app\build\outputs\apk\debug\app-debug.apk
adb shell am start -n io.tams.mobile/.MainActivity
```

On macOS or Linux, run `sh ./gradlew testDebugUnitTest assembleDebug` and use the slash-separated APK path. JVM test results are in `app/build/reports/tests/testDebugUnitTest/index.html`.

## Release signing

Generate a private Android release key once. Keep an encrypted backup of the key and its passwords.

```powershell
& "$env:JAVA_HOME\bin\keytool.exe" -genkeypair -v -storetype PKCS12 -keystore tams-release.keystore -alias tams -keyalg RSA -keysize 3072 -validity 10000
```

Create the ignored file `android/keystore.properties`. Use an absolute path or a path relative to `android/` and use forward slashes. Set the same store and key password for the PKCS12 keystore created above.

```properties
storeFile=tams-release.keystore
storePassword=replace-with-your-private-store-password
keyAlias=tams
keyPassword=replace-with-your-private-key-password
```

```powershell
.\gradlew.bat assembleRelease
& "$env:ANDROID_HOME\build-tools\35.0.0\apksigner.bat" verify --verbose --print-certs .\app\build\outputs\apk\release\app-release.apk
adb install -r .\app\build\outputs\apk\release\app-release.apk
```

A device that already has the debug build requires a different test device or removal of the debug install before installing a release signed by another key. Uninstalling erases private app data and Offline Mock chunks. Keep the same signing key for future direct-distribution updates. Treat the debug key as development-only.

## Transfer behavior

- Upload uses Android's document picker. Keep the source accessible until staging finishes. The app checkpoints chunk placement and retries uncertain writes using the same logical operation ID and route. Relay-side replay durability depends on the provider and Worker receipts.
- The public default relay is configurable under Preferences. Live route limits come from the configured relay. If the relay is unreachable, Upload offers a local Offline Mock route. Offline Mock manifests use the Windows JSON schema, but their chunk data resides only in the Android app's private storage. Live manifests can reconstruct on Windows through the same configured relay.
- Downloads checks the stored local URI against the whole-file digest before reuse. A remote reconstruction needs each chunk digest and a matching whole-file digest before the app publishes it to public Downloads. Android 8–9 asks for storage permission. Android 10 and newer uses MediaStore.
- Transfers use WorkManager and a data-sync foreground notification. Android can quota or stop long-running work. Reopen Transfers to resume an interrupted job. Denying notifications can hide progress from the notification drawer.
- Admin tokens live in memory while Admin Studio is open. Its upload log contains metadata only and cannot open guest files. Admin credentials come from the configured relay administrator.

## Device smoke test

1. Turn off networking, open Upload, wait for Offline Mock, and select two files. Start the batch. Background the app or lock the screen and check transfer progress after reopening.
2. Pause a large transfer, restart the app, resume it, then verify the uploaded entry appears in Library. Download it and compare the resulting SHA-256 to the original. Delete the result from Android Downloads and download it again.
3. Export a live manifest and import it on Windows with the same relay. Export a Windows v5 live manifest and import it in Android. Confirm the downloaded digests on both platforms.
4. On a relay you control, check that Admin rejects invalid credentials and shows only session and upload metadata after valid sign-in. Sign out, then confirm activity is no longer displayed.

The repository MIT license applies to this app.
