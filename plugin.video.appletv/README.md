# Apple TV for Kodi (experimental)

Sign in with your Apple ID and browse **Apple TV+ Originals**, **live sports**
and your **iTunes movie and TV library** in Kodi, with playback through
**InputStream Adaptive** using **Widevine** DRM.

> ⚠️ **Experimental. Desktop needs Kodi 21+; Android needs Kodi 22+** (with the
> matching InputStream Adaptive). Desktop plays in standard definition (up to
> 540p); a Widevine-L1 Android device on Kodi 22 plays HD — see *Current
> status* for why.
> Everything here is reconstructed from real `tv.apple.com` browser captures;
> Apple documents none of it and can change it at any time.

## Current status

| Piece | Status |
|-------|--------|
| Apple ID sign-in + two-factor (trusted device or SMS) | ✅ Matches the real web flow (authorize → SRP with *no-username-in-x* + `X-Apple-HC` hashcash → 2FA → trust) |
| Apple-ID login → `media-user-token` (store login) | ✅ `POST auth.tv.apple.com/auth/v1/web` mints it automatically after sign-in |
| Browse Apple TV+, MLS and Formula 1 tabs, search | ✅ Real shelf titles, every shelf on a tab, every item in a shelf |
| Artwork | ✅ Tall posters and wide stills each requested at their own aspect ratio, so neither is cropped |
| Trailers and bonus content | ✅ Context menus on movies and shows; taken from the title's own detail response |
| Watch history / Continue Watching | ✅ Progress reported to Apple during playback, so titles resume on your other devices |
| Sports clips (highlights, interviews, key plays) | ✅ Played from the stream the shelf lists inline — Apple gives these no detail endpoint |
| Show → episode browsing | ✅ Shows open to their episode list with S/E metadata |
| Playback resolve (`/uts/v3/movies/{id}`, `/episodes/{id}`) | ✅ Returns the `hlsUrl` for the entitled feature (not the trailer) |
| Widevine licence exchange (`fpsRequest`) | ✅ Local proxy wraps the challenge in Apple's JSON envelope; the returned key id always matches the requested one |
| Key id delivery (`KEYID` + `tenc` patching) | ✅ Apple omits both; the proxy recovers the key id from the PSSH and supplies it |
| Your **iTunes library** (purchased/rented films and TV), Family Sharing | ✅ Lists via the app's own MediaAPI route on the ordinary Apple TV+ sign-in; mark-watched and resume sync with Apple |
| **Audio decryption and playback** | ✅ Works (desktop Kodi 21+; Android needs Kodi 22 — see *HD/4K on Android*) |
| **Video decryption and playback** | ✅ Works on Kodi 21+ (ISA 21+); SD on desktop, HD on L1 Android (Kodi 22) |

### Requirements and limits for playback

The addon requires **Kodi 21 or newer** on desktop and **Kodi 22 or newer on
Android** (see *HD/4K on Android* for the ISA 21 Android audio-licensing bug
behind that). DRM is configured to match the installed InputStream Adaptive:
the JSON `inputstream.adaptive.drm` property on **ISA 22.1.5+ (Kodi 22)**, and
the **legacy individual DRM properties** on **ISA 21 (Kodi 21)**. Kodi 20 and
earlier are not supported — their ISA predates 21, and in practice the
Widevine CDMs available there are frequently revoked or unstable, so DRM
playback fails or crashes even when the addon otherwise runs.

Three constraints decide which stream is played, all enforced automatically by
the manifest proxy:

1. **Standard definition (up to 540p on desktop).** Apple keys every quality
   tier separately, and the tiers above ~540p demand output protection a
   software (L3) Widevine CDM cannot provide: Apple still issues the licence,
   but flags those keys output-restricted (`OnSessionKeysChange` status 3), so
   the L3 CDM refuses them and the DRM session fails. The **540p tier's key
   comes back usable** (status 1) and plays, so that is the default height cap
   — verified on desktop L3 (540p plays with 5.1 audio, 720p is
   output-restricted), the same ~540p ceiling the Netflix add-on hits on L3.
2. **H.264 only.** Encrypted video is decoded inside the CDM, whose decoder
   does not handle HEVC (`ToCdmVideoCodec: Unknown video codec 5`). Apple
   publishes H.264 at every tier, so non-H.264 variants are skipped.
3. **No Dolby Vision or HDR.** Kodi decodes Dolby Vision Profile 5 as plain
   HEVC, which renders with badly shifted colours, so those variants are
   skipped too.

Raising the height cap on hardware with stronger output protection is
possible, but on a typical desktop the CDM will refuse the key.

### HD/4K on Android (hardware Widevine L1) — needs Kodi 22

The SD limit above is a property of the **software Widevine L3** CDM on
desktop, not of the addon. On a **Widevine-L1-certified Android device** (most
phones, an Nvidia Shield, a certified Android TV box), Kodi's InputStream
Adaptive uses the device's own **hardware Widevine (L1)** via MediaCodec, which
can attest the HDCP output protection the higher tiers require. The addon
serves the **HD (HDCP TYPE-0) tiers, up to 1080p**, and leaves 4K/HDR (HDCP
TYPE-1) out — Apple grants an L1 device those keys too, but the addon caps at
1080p — so L1 playback tops at HD. Verified on an L1 Android device (Samsung
SM-F956U, Kodi 22 / ISA 22): the **1080p H.264 (TYPE-0) tier** licences with
key status USABLE and renders through the secure decoder, with **Dolby Digital
5.1 audio**, no bypass. The addon probes the Widevine level at playback and, on
L1, lifts the default SD height cap to **1080 automatically** (a cap the user
changed themselves is left alone; HEVC SDR can be enabled in the settings, but
4K/HDR (TYPE-1) is not served). It also requests a **secure MediaCodec** on
Android so those L1-protected frames actually display (a non-secure decoder
shows black).

**Android requires Kodi 22.** On Kodi 21, InputStream Adaptive's Android
decrypter hardcodes `HasLicenseKey() { return true; }`
(`src/decrypters/widevineandroid/WVCencSingleSampleDecrypter.cpp:178` in ISA
21.5.x): the first DRM session claims to hold *every* key, so ISA shares it
with all streams and **never requests a licence for the audio key**. Apple
keys audio separately from video, so on Kodi 21 Android the video plays but
audio can never decrypt (`CDVDAudioCodecAndroidMediaCodec::Decode
ExceptionCheck` on every sample, playback buffers endlessly). ISA 22 replaced
the stub with a real per-key check (`HasKeyId`), and both licences are then
requested and granted — verified in the same device's logs, Kodi 21 vs Kodi
22. Desktop Kodi 21 is unaffected (its decrypter checks keys properly).

### What the addon has to do that Apple does not

- Apple sends no `KEYID` on `#EXT-X-KEY` and an all-zero `tenc` default_KID.
  Both are filled in from the key's PSSH, otherwise InputStream Adaptive asks
  the CDM to decrypt with a key that was never licensed.
- Apple's licence server wants the challenge wrapped in a JSON envelope with
  the matching key's `uri`, `adamId` and `svcId`; a local proxy does that
  translation, matching each challenge to its key by key id. The proxy is
  bound to localhost and authenticated with a per-session secret, so no other
  local process or web page can drive it or reach the account tokens.
- Apple leaves the opening chapters unencrypted and starts encryption several
  chapters in, so the DRM session is pre-initialised via `pre_init_data`.

## Reality check — please read

Apple protects Apple TV+ and iTunes video with DRM, and **which** DRM depends
on the client:

| Client | DRM used | Works in Kodi? |
|--------|----------|----------------|
| iPhone / iPad / Mac / Apple TV / Safari | **FairPlay** | ❌ Kodi cannot decrypt FairPlay |
| Android, Android TV, Chrome/web | **Widevine** | ✅ Kodi decrypts Widevine via InputStream Adaptive |

This addon works by **mimicking the Apple TV web/Android client**, so Apple
serves **Widevine** streams that Kodi *can* decrypt — the same technique the
Netflix and Disney+ Kodi addons use.

Two hard limits remain and neither can be coded away:

1. **Standard definition on desktop (max ~540p).** Kodi ships the **software
   Widevine L3** CDM, and Apple flags the keys for tiers above ~540p as
   output-restricted, which an L3 CDM cannot use — so desktop tops out at the
   540p tier (verified: 540p plays, 720p comes back output-restricted). HD
   (up to 1080p) needs the hardware **Widevine L1** DRM, which desktop Kodi
   does not have. **A Widevine-L1-certified Android device running Kodi 22 is
   the exception** — there Kodi uses the device's hardware L1 and plays HD up
   to 1080p (see *HD/4K on Android* above; 4K/HDR is not served, and Kodi 21
   Android cannot license the audio track).
2. **Apple gives no public API.** Sign-in, two-factor auth, the catalogue and
   the playback/licence endpoints are all reverse-engineered from Apple's web
   app. Apple changes these deliberately to break unofficial clients, so parts
   of this addon **will need updating over time**, and some may need adjusting
   before they work at all against your account/region.

If you want full-quality Apple TV+ on your TV, use a real Apple TV app on
supported hardware.

## Features

- Apple ID sign-in with two-factor authentication (SRP-6a web flow)
- Browse the Apple TV+, MLS and Formula 1 tabs (all of each tab's shelves); the
  brand tabs are read live from Apple's own navigation, and Apple TV Channels
  the account is subscribed to are listed too
- Browse categories (Kids & Family, Sci-Fi, ...), MLS club pages and F1 Grand Prix weekends as folders
- Show → season → episode browsing, with episode counts per season
- **My iTunes Library** — your purchased/rented films and TV, grouped into Films
  and TV Shows (television by season), on the ordinary Apple TV+ sign-in (no
  separate store login needed). Includes **Family Sharing**: each member who
  shares purchases is listed, with their shared films and TV, browsable by genre
- Search with Apple's suggestions, or browse when nothing is typed
- The tab's own shelves, including your **Continue Watching** (which mixes in
  iTunes films in progress) and **Watchlist**, when signed in
- **Mark watched** on a title, episode or iTunes purchase — recorded on your
  Apple account (via play-history, the way the Apple TV app does), so it leaves
  Continue Watching and shows as watched on your other devices
- **Play trailer** and **Bonus content** context-menu entries on movies and shows
- **Follow club** / **Unfollow club** on clubs, with a **Following** folder listing them
- **Add to / Remove from Watchlist** on any title, episode or event
- **Related** rows, match **Clubs**, and a feed picker for matches (full replay / recap / commentary language)
- Subscription status in settings
- Widevine playback through InputStream Adaptive (standard definition)

## Requirements

- **Kodi 21 or later with InputStream Adaptive 21 or later.** This is enforced
  in `addon.xml`. DRM setup adapts to the installed ISA: the JSON
  `inputstream.adaptive.drm` property on ISA 22.1.5+ (Kodi 22), and the legacy
  individual DRM properties on ISA 21 (Kodi 21). Kodi 20 and earlier are not
  supported.
- **Widevine CDM** — the addon uses *InputStream Helper* to install it
  automatically on supported platforms (x86/ARM Linux, Android, Windows).
  Widevine is **not** available on some platforms (e.g. iOS, and Apple silicon
  without the Android runtime). A **revoked or unstable** CDM causes licence
  refusals (`status -1021`) or crashes on decrypt regardless of the addon; if
  that happens, install a fresh, known-good CDM (e.g. via *InputStream Helper*'s
  version picker) before assuming the addon is at fault.
- An **Apple ID** with an active Apple TV+ subscription and/or iTunes purchases

## Installation

Install from the Breezyslasher repository, or from zip:
`plugin.video.appletv-<version>.zip`.

## First run

1. Open the addon → **Sign in with Apple ID**.
2. Enter your Apple ID email and password.
3. If prompted, enter the **six-digit code** that appears on your trusted Apple
   devices.
4. Browse **Apple TV+ Originals** or **Search**, open a show for its episodes,
   and press play.

## Settings

- **Storefront ID** — `143441` is the United States. Change for other regions.
- **Locale** — e.g. `en-US`, `en-GB`.
- **OAuth widget key override** — advanced. The key that identifies the Apple TV
  web client to Apple's sign-in service. Leave blank to use the built-in
  default; set it only if sign-in stops working and you have captured a current
  key from a browser session at `https://tv.apple.com`.
- **Maximum video height** — advanced, `540` by default (the highest tier a
  desktop L3 CDM can use; on an L1 device it is lifted to 1080 automatically).
  Tiers above ~540p use keys Apple flags output-restricted, so raising this on
  desktop generally stops playback; `0` removes the limit.
- **Standard dynamic range only** — advanced, on by default. Skips Dolby Vision
  and HDR variants, which Kodi renders with shifted colours.
- **H.264 only** — advanced, on by default. The CDM's decoder cannot decode
  HEVC, so those variants are skipped.
- **media-user-token / Manifest URL override** — advanced debug inputs. Paste
  values captured from `tv.apple.com` to exercise playback without signing in.

## Troubleshooting & helping it improve

Because Apple's endpoints are private, the most useful thing when something
fails is a Kodi debug log. Enable **Settings → System → Logging → Enable debug
logging**, reproduce the problem, and look for `[plugin.video.appletv]` lines —
the addon logs the raw shapes of Apple's responses when it can't map them, which
is exactly what's needed to correct the catalogue or playback parsing.

Common cases:

- **Sign-in fails immediately** — Apple may have rotated the OAuth widget key,
  or changed the SRP flow. Capture a current key (see settings) or open an issue
  with the logged status codes.
- **"Playback could not be resolved"** — you may not be signed in, or the title
  is not in your subscription/region. The addon logs whether it obtained a
  `media-user-token` and an `hlsUrl`.
- **Audio plays but the picture is black, or playback stops part way in** —
  almost always the quality tier. Apple leaves the opening chapters
  unencrypted, so trouble starts at the first encrypted chapter. Check the log
  for `status 3` (the CDM refusing an output-restricted key: lower *Maximum
  video height*) or `Unknown video codec 5` (an HEVC variant: enable *H.264
  only*).
- **Nothing plays** — check the log for `DRM property set (json drm ...)` or
  `DRM property set (legacy properties ...)`; the addon logs which form it used
  for your ISA. A licence refusal with `status -1021`, or a crash right after
  `License OK`, points at a revoked/unstable Widevine CDM rather than the addon
  — reinstall a known-good CDM. On Kodi 20 or older (ISA < 21) the addon does
  not install at all.

## Reporting a problem

Run **Settings → Account → Test connection** and add its report to the bug
report. It checks the sign-in, Apple's tokens, the catalogue, search, live
sports and a stream address, and holds no private data (counts and error codes
only). Kodi's log has the full details; read it before sharing it.

## Legal

Not affiliated with or endorsed by Apple Inc. Apple, Apple TV, Apple TV+ and
iTunes are trademarks of Apple Inc. Use only with your own account and content
that you are entitled to access. This addon does not circumvent DRM — playback
relies on the standard Widevine CDM decrypting content for an authenticated,
licensed session, exactly as a browser would.

## License

GPL-3.0-or-later
