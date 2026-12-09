#!/bin/bash
# Builds Outreach.apk (private, sideloaded). Needs: brew cask android-commandlinetools + "platforms;android-35" "build-tools;35.0.0".
set -e
cd "$(dirname "$0")"
SDK=/opt/homebrew/share/android-commandlinetools; BT=$SDK/build-tools/35.0.0; AJ=$SDK/platforms/android-35/android.jar
OUT=build/$(date +%s); mkdir -p "$OUT/classes" "$OUT/gen"
PASS=$(security find-generic-password -s phd-mailer -a ANDROID_KEYSTORE_PASSWORD -w 2>/dev/null || true)
if [ ! -f release.keystore ]; then
  PASS=$(openssl rand -hex 16)
  security add-generic-password -U -s phd-mailer -a ANDROID_KEYSTORE_PASSWORD -w "$PASS"
  keytool -genkeypair -keystore release.keystore -alias outreach -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass "$PASS" -keypass "$PASS" -dname "CN=Outreach, O=Outreach Agent" >/dev/null 2>&1
fi
"$BT/aapt2" compile --dir res -o "$OUT/res.zip"
"$BT/aapt2" link "$OUT/res.zip" -I "$AJ" --manifest AndroidManifest.xml -A assets --java "$OUT/gen" -o "$OUT/base.apk"
javac --release 17 -cp "$AJ" -d "$OUT/classes" $(find src "$OUT/gen" -name '*.java') 2>&1 | grep -v "^warning\|^Note\|^1 warning" || true
"$BT/d8" --min-api 30 --lib "$AJ" --output "$OUT" $(find "$OUT/classes" -name '*.class')
cp "$OUT/base.apk" "$OUT/unsigned.apk"; (cd "$OUT" && zip -q -j unsigned.apk classes.dex)
"$BT/zipalign" -f 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"
KSPASS="$PASS" "$BT/apksigner" sign --ks release.keystore --ks-pass env:KSPASS --key-pass env:KSPASS --out Outreach.apk "$OUT/aligned.apk"
"$BT/apksigner" verify Outreach.apk && ls -la Outreach.apk
