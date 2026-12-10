#!/usr/bin/env bash
# Makes a new Android release signing key for Decoded and loads it into the repo's
# GitHub Actions secrets. Run it on your own computer, never in CI.
#
# Needs: keytool (comes with any JDK, e.g. `sudo apt install openjdk-17-jdk-headless`
# or Android Studio's bundled JDK) and, optionally, the GitHub CLI (`gh auth login`).
#
# Usage:  bash scripts/new-signing-key.sh [output-folder]
set -euo pipefail

OUT_DIR="${1:-$HOME/decoded-signing}"
ALIAS="decoded-release"
KEYSTORE="$OUT_DIR/decoded-release.keystore"

command -v keytool >/dev/null || { echo "keytool not found. Install a JDK first (see the top of this script)."; exit 1; }
mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"
if [ -e "$KEYSTORE" ]; then
  echo "$KEYSTORE already exists. Move it away first; this script never overwrites a key."
  exit 1
fi

echo "Choose a keystore password (at least 6 characters). You will type it again for the secrets."
read -r -s -p "Password: " PASS; echo
read -r -s -p "Again:    " PASS2; echo
[ "$PASS" = "$PASS2" ] || { echo "Passwords differ."; exit 1; }
[ "${#PASS}" -ge 6 ] || { echo "Too short."; exit 1; }

keytool -genkeypair -v \
  -keystore "$KEYSTORE" -storetype PKCS12 \
  -alias "$ALIAS" -keyalg RSA -keysize 4096 -validity 10000 \
  -storepass "$PASS" -keypass "$PASS" \
  -dname "CN=Decoded, O=gogul098, C=IN"
chmod 600 "$KEYSTORE"

echo
echo "New key fingerprint:"
keytool -list -v -keystore "$KEYSTORE" -storepass "$PASS" -alias "$ALIAS" | awk '/SHA256:/{print "  " $2; exit}'
echo

if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  read -r -p "Upload the four secrets to GitHub now with gh? [y/N] " yn
  if [ "${yn:-n}" = "y" ] || [ "${yn:-n}" = "Y" ]; then
    REPO="${REPO:-gogul098/Decoder}"
    base64 < "$KEYSTORE" | tr -d '\n' | gh secret set KEYSTORE_B64 -R "$REPO"
    printf '%s' "$PASS"  | gh secret set KEYSTORE_PASSWORD -R "$REPO"
    printf '%s' "$ALIAS" | gh secret set KEY_ALIAS -R "$REPO"
    printf '%s' "$PASS"  | gh secret set KEY_PASSWORD -R "$REPO"
    echo "Secrets updated on $REPO."
  fi
else
  echo "GitHub CLI not signed in. Add these four repository secrets by hand"
  echo "(GitHub → Decoder → Settings → Secrets and variables → Actions → New repository secret):"
  echo "  KEYSTORE_B64       contents of: base64 < \"$KEYSTORE\" | tr -d '\\n'"
  echo "  KEYSTORE_PASSWORD  the password you just chose"
  echo "  KEY_ALIAS          $ALIAS"
  echo "  KEY_PASSWORD       the password you just chose"
fi

echo
echo "BACK UP $KEYSTORE and its password somewhere private (password manager, encrypted drive)."
echo "If you lose them, every user has to uninstall and reinstall the app again."
