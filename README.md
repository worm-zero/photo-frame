# Photo Frame

An Android app that turns a tablet into a digital photo frame. It shows photos at random from
your OneDrive Pictures folder, always has the next photo downloaded and ready, and switches
the screen off overnight.

**What it does**

- **Your Pictures folder, at random.** It builds a list of every photo in OneDrive's Pictures
  folder and everything beneath it (including Camera Roll), skipping screenshots. It then picks
  at random and avoids repeating recent photos. It checks for new photos every 6 hours.
- **Preloading.** Three photos are always downloaded ahead, and the next one is decoded while
  the current one is on screen, so each change is an instant cross-fade.
- **Light on data.** OneDrive sends each photo pre-shrunk to the screen size (and converts
  iPhone HEIC photos to JPEG), so photos are typically a few hundred KB rather than several MB.
- **Works offline.** The last 300 photos shown are kept on the tablet, so the slideshow keeps
  going if the Wi-Fi drops.
- **This month in past years (optional).** Show only photos taken in the current calendar
  month, from every year. It moves on by itself each month.
- **On this day.** About 1 photo in 5 is one taken on today's date in an earlier year, marked
  with a small clock icon and "N years ago" by the date (Settings › Slideshow; Off, Sometimes
  or Often). The same one isn't repeated within 2 hours.
- **Event names.** Where the photo review tool has given a folder a name (*Skiing in Flaine*),
  it shows above the date (Settings › Slideshow › Show event names).
- **Screen schedule.** By default the screen is on 07:00 to 22:30. You can change the times
  in settings or turn the schedule off.
- **Controls.** Tap the right of the screen for the next photo, or the left third to go back
  through the last 50 photos shown. Long-press for a menu: see where the photo is in OneDrive,
  rotate it, hide it (it never appears again), or open settings. Rotating and hiding only affect the frame; nothing is
  changed in OneDrive. Settings › Photo list › Hidden on this frame lists hidden photos and can
  show any of them again.

---

## Setting it up

There are four stages. Stages 1 and 2 are done once on a computer. Stages 3 and 4 are on the tablet.

### 1. Register the app with Microsoft (about 10 minutes, once)

Microsoft only lets an app read OneDrive if it has been registered. Registration is free.

1. **Sign in.** Go to <https://entra.microsoft.com> and sign in with the **personal Microsoft
   account** that holds your photos.
   - Since June 2024, Microsoft requires every app to be registered inside a directory. If
     you're told you don't have one, the usual route is a free Azure account
     (<https://azure.microsoft.com/free>). Microsoft asks for a card to verify you, but
     registering an app costs nothing.
   - Don't use your work directory for this.
2. **Start a new registration.** Open **App registrations → New registration**.
   - Name: `Photo Frame`
   - Supported account types: **Personal Microsoft accounts only**
   - Redirect URI: leave blank
   - Click **Register**.
3. **Copy the ID.** Copy the **Application (client) ID**. It looks like
   `1a2b3c4d-....`.
4. **Allow tablet sign-in.** Go to **Authentication** in the left menu. Under
   *Advanced settings*, set **Allow public client flows** to **Yes**, then click **Save**.

That's all. You don't need a client secret.

**Optional:** paste the client ID after `photoframe.clientId=` in `gradle.properties` before
stage 2. It's then built into the app, so you won't have to type it on the tablet.

### 2. Put the code on GitHub so it builds the app (about 10 minutes, once)

1. **Create the repository.** Create a free account at <https://github.com>, then create a new
   **private** repository called `photo-frame`.
2. **Upload the files.** On the repository page, click **uploading an existing file**. Drag in
   the *contents* of this folder (not the folder itself), including the hidden `.github` folder,
   then click **Commit**.
   - On a Mac, press Cmd+Shift+. in Finder to see hidden folders.
3. **Add the signing key.** Under **Settings → Secrets and variables → Actions**, add two
   repository secrets: `KEYSTORE_PASSWORD` and `KEYSTORE_BASE64` (the signing key, base64-encoded).
   The key is never stored in the code. Every build must use the same key, or updates won't
   install over the previous version.
4. **Wait for the build.** Click the **Actions** tab and wait about 5 minutes for the green tick.
5. **Find the download.** Open **Releases** on the right of the repository page. Each build
   shows up there as `PhotoFrame-N.apk`.

Each time the code changes, GitHub builds a new version. The app checks for new builds twice
a day and installs them itself (see *Updates* below). Installing one by hand over the old one
also keeps your settings and sign-in.

### 3. Install it on the tablet

1. **Download the app.** On the tablet, open Chrome, sign in to GitHub, go to your repository's
   **Releases** and tap the `.apk` file.
2. **Install it.** Open the download. Android will ask you to allow installs from Chrome:
   allow it, then tap **Install**.
3. **Open it.** Open **Photo Frame**. Settings open automatically the first time.

### 4. Connect OneDrive and set up the tablet

**Connect OneDrive**

1. **Enter the ID.** Paste the client ID, if it isn't already filled in.
2. **Sign in.** Tap **Sign in to OneDrive**. The tablet shows a code. On your phone, go to
   <https://microsoft.com/link>, enter the code, sign in and allow access.
3. **Start the slideshow.** Tap **Back to the slideshow**. The first time, it lists your whole
   library. A large library can take a few minutes, and the screen shows progress.

**Recommended tablet settings** (the buttons in Photo Frame settings open most of these)

- **Screen lock:** set to **None**, so the frame can wake up by itself in the morning.
- **Screen timeout:** set to **1 or 2 minutes**. The app keeps the screen on during the day
  anyway. This only affects bedtime.
- **Allow the slideshow to wake up in the morning:** turn on "Display over other apps".
- **Allow instant screen-off at bedtime** (optional): switches the screen off right on time,
  rather than after the timeout.
- **Battery settings:** set Photo Frame's battery use to **Unrestricted** if the tablet offers
  it, so Android doesn't pause it.
- **Charge limit:** if the tablet can stop charging at 80–85%, turn that on as well. If it
  can't, a **Shelly Plus Plug** can do it instead (see below).

**Charging with a Shelly plug** (optional)

If the tablet can't limit its own charging, plug its charger into a Shelly Plus Plug (Gen2 or
later) on the same Wi-Fi. In Photo Frame settings → **Charging with a Shelly plug**:

1. Tap **Find the plug** (or type its IP address from the Shelly app).
2. Tap **Test the plug** to check the tablet starts and stops charging.
3. Turn on **Control charging with the plug**, and tap **Let the frame work in the background**.

The frame switches the plug on when the battery falls to 30% and off at 80% (both adjustable),
checking every 5–15 minutes. It talks to the plug only on your home network, with no Shelly
account. Whenever it switches the plug off, the plug is also told to switch itself back on
within 3 hours, and to come on after a power cut, so the tablet still charges if the frame
ever stops working or loses Wi-Fi. (Overnight, that can mean a short top-up before the battery
reaches 30%: that's expected.) Turn
off the plug's login protection in the Shelly app, or the frame can't control it.
- **Make Photo Frame the home screen** (optional): the frame then starts by itself after a
  power cut. You can switch back in Android settings at any time.

---

## Updates

The app checks this repository's latest GitHub release twice a day, and you can check at any
time with **Check for an update now** in settings. For this to work, the repository must be
**public**, because the tablet has no GitHub sign-in.

- **First update:** Android asks you to allow Photo Frame to install apps, and to confirm the
  update.
- **Later updates:** on Android 12 and later, they normally install without asking.
- **Play Protect:** Google Play Protect may warn about or block an update, because the app can
  update itself. Tap **Install anyway** if you see it.
- **Safety:** Android only accepts an update signed with the same key as the installed app, so
  a tampered file is always rejected. That is why the signing key must stay secret.

## Good to know

- **Removing the app:** if you allowed instant screen-off, turn it off first (Android settings
  → Security → Device admin apps), otherwise Android won't let you uninstall it.
- **Camera photos only:** turn this on to skip screenshots, WhatsApp images and other files
  that weren't taken by a camera.
- **What it can access:** the app asks only to *read* your files (`Files.Read`). It can't change
  or delete anything in your OneDrive.
- **Where your data stays:** your sign-in is stored only on the tablet. Nothing is sent
  anywhere except Microsoft.
