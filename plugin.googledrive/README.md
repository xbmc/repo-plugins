# Google Drive for Kodi

> **To add a Google Drive account, sign in with a Google app of your own.** It's free and takes about 10 minutes: see **[Signing in with your own Google app](#signing-in-with-your-own-google-app)** (version 1.6.13 or later).
> * The add-on's shared Google app doesn't take new sign-ins: Google shows "This app is blocked". There are no plans to change that.
> * Accounts already added through https://drive.signinserver.com don't need to do anything for now. If Kodi asks you to sign in again, use your own Google app.
> * Accounts added before October 31, 2026 through the old sign-in server (drive-login.herokuapp.com) no longer work: add them again with your own Google app.
> * **Kodi 17 or 18:** no longer supported. Please update Kodi to version 19 or later.

Play the videos, music and pictures in your Google Drive on Kodi.
* Any number of accounts
* My Drive, shared drives, Shared with me and Starred
* Search your Drive
* Video and music playback with seeking, and video listings with thumbnails
* Subtitles stored next to a video, with the same name (for example `movie.mkv` and `movie.srt`), are loaded automatically
* The plot, cast and artwork of Kodi .nfo files and pictures stored next to a video (`movie.nfo`, `movie-poster.jpg`, `fanart.jpg`) are shown while browsing
* Pictures full screen, as a slideshow, or as an auto-refreshed slideshow that picks up new pictures
* Export videos and music to the Kodi library (.strm files)
* Use Google Drive as a source in Kodi's file manager (add `http://localhost:8587/source/` as a source)
* Read-only: the add-on never changes or deletes your files
* Sign in from your phone or computer with a short code shown in Kodi: your password is only entered on Google's pages
* Your sign-in depends only on you: new accounts use [a Google app of your own](#signing-in-with-your-own-google-app)

This program is not affiliated with or sponsored by Google.

## Video quality

Videos play in their original quality: Google's API only gives access to the original file, not the lower-quality versions the Drive website plays. If a video stutters on a slow connection:
* Give Kodi a larger buffer: raise **Memory size** in **Settings → Services → Caching** (Kodi 21 or later, Advanced settings level). On Kodi 19 and 20 the same settings go in advancedsettings.xml. See [Kodi's caching settings](https://kodi.wiki/view/Settings/Services/Caching).
* Or store a lower-bitrate copy of the video in your Drive, made with a converter such as [HandBrake](https://handbrake.fr).

## Signing in with your own Google app

New accounts sign in with a Google app of your own, created in a Google Cloud project, because the add-on's shared app doesn't take new sign-ins. Your sign-in then depends only on you. It's free, takes about 10 minutes, and needs Google Drive 1.6.13 or later.

1. Open the [Google Cloud console](https://console.cloud.google.com) with any Google account and create a project (for example "My Kodi").
2. In **APIs & Services → Library**, find **Google Drive API** and select **Enable**.
3. Open **[Google Auth Platform](https://console.cloud.google.com/auth/overview)** and select **Get started**:
   * App name: anything, for example "My Kodi". User support email: yours.
   * Audience: **External**. Contact information: your email. Accept the policy and select **Create**.
4. In **Branding**, fill in and save:
   * Application home page: `https://drive.signinserver.com`
   * Application privacy policy link: `https://drive.signinserver.com/privacypolicy`
   * Authorized domains: `signinserver.com`
   * Leave the logo empty: an app with a logo needs Google's verification.
5. In **Data access**, select **Add or remove scopes**, add `https://www.googleapis.com/auth/drive.readonly` under **Manually add scopes**, and save.
6. In **Audience**, select **Publish app** and confirm, so the status is **In production**. Don't submit it for verification. (In **Testing**, Google ends your sign-in every 7 days.)
7. In **Clients**, select **Create client**:
   * Application type: **Web application**.
   * Authorized redirect URIs: `https://drive.signinserver.com/callback`
   * Select **Create**, and copy the **Client ID** and **Client secret**, or download the JSON: Google doesn't show the secret again. A new client can take a few minutes to start working.
8. In Kodi, add an account in the Google Drive add-on. On https://drive.signinserver.com, enter the code, select **Continue**, paste the client ID and secret, and select **Continue** again. The code lasts 3 minutes, so have both ready first.
9. Google says it hasn't verified the app: it's yours. Select **Advanced**, then **Go to (your app's name)**, and allow access.

Kodi keeps your app's client ID and secret with the account and renews the sign-in with Google directly, without the sign-in server. The sign-in server only holds them in memory during the sign-in, and never stores them. You can use the same app on all your Kodi devices. Removing the account in Kodi can revoke its access; deleting the project ends it for every device.

## Installation

* From the **Kodi Add-on repository** (Add-ons → Install from repository → Kodi Add-on repository → Video add-ons).
* From **[my repository](https://github.com/cguZZman/repository.plugins)**, which gets new versions first.
* Manually, from a zip of the source code. Install the latest **[common module](https://github.com/cguZZman/script.module.clouddrive.common)** first.

### Getting updates from my repository

New versions reach [my repository](https://github.com/cguZZman/repository.plugins) first, and the official Kodi repository after Team Kodi's review. Kodi 19 and later only updates add-ons that are also in the official repository from there. To get my repository's versions as soon as they're out, set **Settings → System → Add-ons → Update official add-ons from → Any repositories**.

## Support this project

The add-ons and the sign-in service are free and open source, and run by one developer for everyone using Google Drive, OneDrive, Dropbox and pCloud in Kodi. Keeping the service online, and the add-ons working as the services change, takes time and money. If you find them useful, you can support the project on **[GitHub Sponsors](https://github.com/sponsors/cguZZman)**, monthly or once.
