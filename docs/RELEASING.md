# Releasing Gatepath (Android and desktop)

The Android release pipeline (ROADMAP P2.2) is **tag-triggered**: pushing a tag
like `v1.0.0` runs `.github/workflows/release.yml`, which builds the release
**AAB** (Play) + **APK**, generates a CycloneDX **SBOM**, and publishes a GitHub
Release with all three.

Signing is **optional** but required for a real release. The pipeline runs
without a keystore (producing clearly-labelled **unsigned** artifacts), so CI
never breaks; configure the secrets below to produce **signed** artifacts.

> The signing keystore is **never** stored in the repo. Keep it and its
> passwords somewhere safe and backed up: losing the key means you can no longer
> ship updates to an existing Play listing. (F-Droid is unaffected — it signs
> with its own key; see below.)

## 1. Generate a release keystore (one-time)

```bash
keytool -genkeypair -v \
  -keystore gatepath-release.keystore \
  -alias gatepath \
  -keyalg RSA -keysize 4096 -validity 10000
# You'll be prompted for a store password, a key password, and a distinguished
# name. Record the alias ("gatepath") and both passwords.
```

Store `gatepath-release.keystore` offline/securely. Do **not** commit it.

## 2. Configure the GitHub secrets (one-time)

`build.gradle.kts` reads the keystore from four env vars; the workflow supplies
them from these repository secrets:

| Secret | Value |
|---|---|
| `ANDROID_KEYSTORE_BASE64` | the keystore file, base64-encoded |
| `ANDROID_KEYSTORE_PASSWORD` | the store password |
| `ANDROID_KEY_ALIAS` | the key alias (`gatepath`) |
| `ANDROID_KEY_PASSWORD` | the key password |

```bash
# GNU coreutils (Linux):
base64 -w0 gatepath-release.keystore | gh secret set ANDROID_KEYSTORE_BASE64
# macOS / BSD (no -w flag):
#   base64 gatepath-release.keystore | tr -d '\n' | gh secret set ANDROID_KEYSTORE_BASE64
gh secret set ANDROID_KEYSTORE_PASSWORD   # paste when prompted
gh secret set ANDROID_KEY_ALIAS --body gatepath
gh secret set ANDROID_KEY_PASSWORD        # paste when prompted
```

Without `ANDROID_KEYSTORE_BASE64` the release builds unsigned and says so in the
release notes.

## 3. Cut a release

The version PR prepares Gatepath 1.2.3 with Android version code 7.

1. Update each version source in the same PR.

   | Component | Files and fields |
   | --- | --- |
   | Android | `android/app/build.gradle.kts` — increase `versionCode` and set `versionName` |
   | Desktop Python | `desktop/pyproject.toml` project version, `desktop/gatepath/__init__.py` module version, and `desktop/gatepath/__main__.py` CLI version |
   | Rust helper | `desktop/gatepath-netns-helper/Cargo.toml` package version and the helper's own package entry in the adjacent `Cargo.lock` |
   | Fedora RPM | `desktop/gatepath-netns-helper/packaging/gatepath-netns-helper.spec` default version and dated RPM changelog entry |
   | AppStream | A dated desktop release entry in `desktop/com.ventouxlabs.Gatepath.metainfo.xml` |

2. Write the Android-only store notes in
   `fastlane/metadata/android/en-US/changelogs/<versionCode>.txt` (500 characters
   or fewer). In the project changelog, move the unreleased changes under the new
   version and date, add a fresh Unreleased heading, and update the compare links.
   The store submission drafts keep their own source pins until a published tag
   is selected for distribution. See the [distribution guide](../distribution/README.md).
3. Have the version PR reviewed and merged. Once release publication is approved,
   tag the reviewed merge commit and push that tag. The tag starts the release
   workflow.
4. Wait for the release workflow to finish. It publishes the Android AAB and
   APKs, the SBOM, the desktop sysext and Flatpak bundle, and their cosign
   bundles. The GitHub release body records workflow provenance and whether
   the Android artifacts lack a keystore signature.
5. Edit the published GitHub release description and prepend the user-facing
   changes from the matching version section of the tagged `CHANGELOG.md`.
   Preserve the workflow-generated provenance paragraph and any Android signing
   warning. Save and verify that both the version summary and the original
   signing information appear in the published description.

## 4. Verify release provenance (cosign)

Every artifact is signed with **keyless cosign** (Sigstore): the release
workflow's short-lived GitHub OIDC token is exchanged for a Fulcio certificate,
the signature is logged in the public Rekor transparency log, and the result is
a self-contained `<artifact>.cosign.bundle`. There are **no long-lived signing
keys** — verification pins the *identity of the workflow that produced the
artifact*, not a key you have to distribute.

To verify a downloaded artifact (needs [`cosign`](https://docs.sigstore.dev/);
replace `<TAG>` with the release tag, e.g. `v1.0.1`):

Releases up to and including `v1.2.2` were signed with cosign 2.x. Later releases
are signed with cosign 3.x, whose `.cosign.bundle` uses the Sigstore bundle
format: verify those with cosign **2.4.2 or newer**. An older cosign fails with
`bundle does not contain cert for verification`, which is not by itself a sign
of tampering. The commands below are the same for both formats.

```bash
cosign verify-blob \
  --bundle app-release.apk.cosign.bundle \
  --certificate-identity "https://github.com/bearyjd/gatepath/.github/workflows/release.yml@refs/tags/<TAG>" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  app-release.apk
```

`Verified OK` means the artifact was produced by *this repo's* `release.yml` at
that tag. The **same recipe verifies the desktop artifacts** — swap the artifact
and its bundle (the signing identity is the workflow file, not the artifact):

```bash
cosign verify-blob \
  --bundle gatepath-netns-helper.raw.cosign.bundle \
  --certificate-identity "https://github.com/bearyjd/gatepath/.github/workflows/release.yml@refs/tags/<TAG>" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  gatepath-netns-helper.raw
# …and likewise for gatepath.flatpak + gatepath.flatpak.cosign.bundle
```

To accept any tag, swap `--certificate-identity` for
`--certificate-identity-regexp 'https://github\.com/bearyjd/gatepath/\.github/workflows/release\.yml@refs/tags/v.*'`.

This provenance is **independent of** the Android keystore signature (§2): cosign
attests *where the artifact came from*; the keystore attests *the app is signed
for distribution*. An artifact can have valid cosign provenance while still being
keystore-unsigned (the release notes say so when that happens).

## 5. F-Droid

F-Droid is the natural channel for a privacy tool, and it works differently from
Play: **F-Droid builds from source and signs with its own key**, so it does
**not** use your keystore. To publish there:

- The store listing text already lives in-repo at
  `fastlane/metadata/android/en-US/` (title, descriptions, changelogs) — it sits
  at the repo root because that is where F-Droid's fastlane importer scans.
- Submit a build recipe (metadata YAML) to
  [`fdroiddata`](https://gitlab.com/fdroid/fdroiddata) referencing this repo,
  the `v*` tags, and `versionCode`/`versionName`. Keep the build free of
  non-free dependencies (the app is already FOSS with pinned deps).
- Reproducibility helps F-Droid verify builds; the pinned Gradle version catalog
  and lockful CI support this.

## Notes

- **Play upload key vs app signing key.** If you enroll in Play App Signing,
  the keystore above becomes your *upload* key; Google holds the app signing
  key. Either way, keep the upload key safe.
- **Desktop artifacts.** The desktop sysext (`gatepath-netns-helper.raw`, `P2.1`)
  and the Flatpak bundle (`gatepath.flatpak`) are now **attached to every release
  with the same cosign provenance** as the Android artifacts (§4). They are built
  by the `sysext-release` / `flatpak-build` + `flatpak-release` jobs and signed by
  the same workflow identity, so the §4 recipe verifies them unchanged.
- **Never commit** the keystore, passwords, or the base64 blob.
- **Native RPM.** `desktop/gatepath-netns-helper/packaging/build-rpm.sh` builds
  the complete native desktop app/helper/runner package. Fedora desktop CI
  builds, installs and checks its runtime with optional dependencies disabled.
  `release.yml` currently publishes sysext and Flatpak desktop artifacts; it
  does not publish or sign an RPM. The sysext needs the host app/runtime
  installed separately.
