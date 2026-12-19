# Pultwerk01 – software

Round 2.1" screen, needle gauge, speaker and two keys on a Raspberry Pi Zero 2 W, controlled from your phone.

## Install (on the Pi)

```
cd ~
curl -fsSL https://github.com/badr42/pultwerk01/archive/refs/heads/stable.tar.gz | tar xz
cd pultwerk01-stable
bash install.sh
sudo reboot                # only if the installer says interfaces changed
```

The installer sets up `~/desk-display`, installs the packages, switches on SPI (screen) and I²S (amp), and starts the `desk-display@<you>` service and the update timer. Your `config.toml`, `settings.json` and photos are kept. Code from an older install is moved to `releases/pre-update-<date>`.

## Wi-Fi setup

A Pultwerk with no network to join sets itself up from a phone:

1. It opens a hotspot called `Pultwerk-Setup` and shows a QR code. Scan it to join; the name and password are also on the screen.
2. Most phones then open the setup page by themselves. If yours doesn't, the screen shows a second QR code to it (`http://10.42.0.1:8080/wifi`).
3. Pick your network and enter its password. Only 2.4 GHz networks work on the Zero 2 W.
4. On success the screen shows the QR code to the control page for 3 minutes. Put your phone back on your usual Wi-Fi to use it. On failure the hotspot comes back and the page shows what went wrong.

With no saved network the hotspot opens within seconds; holding both keys for 10 s opens it at once when there is no network. If a saved network can't be reached, it waits 3 minutes, then opens the hotspot and tries the saved network again every 5 minutes while nobody is using it, so a router restart sorts itself out. To change networks while connected: **More → Change Wi-Fi network** on the control page. The timings are under `[wifi]` in `config.toml`.

Taking it to another country: set the place under **More → Location** on the control page; the Wi-Fi country follows it.

### Making cards for new units

The setup has to be on the card already, because a new Pi can't download anything until it has Wi-Fi. Make one master card and copy it:

1. Flash Raspberry Pi OS Lite (64-bit) with Imager, install Pultwerk as above, and set the Wi-Fi country you are building for (`sudo raspi-config nonint do_wifi_country SA`).
2. Run `bash ~/desk-display/current/prepare-image.sh`. It wipes your networks, settings, photos and SSH keys, then shuts the Pi down.
3. On your computer, copy the card to an image, and flash that image to each new card. On a Mac, with `N` from `diskutil list`:

```
diskutil unmountDisk /dev/diskN
sudo dd if=/dev/rdiskN of=pultwerk.img bs=4m
```

Every copy has the same login, so change the password on the master before step 2. New cards must be at least as large as the master, so build the master on the smallest card you plan to use.

## Updates

The Pi checks the `stable` branch about once an hour and installs anything new by itself, so you decide when a version goes out by moving that branch (on your computer):

```
git push origin main:stable
```

```
~/desk-display/
  config.toml  settings.json  photos/     yours; updates never replace them
  current -> releases/a91c2e04b7d1        the running version
  releases/                               the last 5 versions
```

A new version must stay running for 60 seconds. If it doesn't, the Pi switches back to the previous version, restores `settings.json`, and skips that commit until a newer one appears.

| On the Pi | |
|---|---|
| See what happened | `journalctl -u desk-update@$USER` |
| Check now | `sudo systemctl start desk-update@$USER` |
| Running version | `readlink ~/desk-display/current` |
| Retry a skipped commit | `rm ~/desk-display/.bad-version` |
| Stop automatic updates | `sudo systemctl disable --now desk-update@$USER.timer` |

To go back on purpose, move the branch to an older commit: `git push --force origin <commit>:stable`.

Updates cover the code and Python packages in `requirements.txt`. New `apt` packages, boot settings and changed service files need `bash install.sh` again; the update log says when a service file changed. New keys added to `config.example.toml` take effect by themselves.

Then open the control page on your phone (same Wi-Fi): the address is printed by the installer and shown as a QR code on the screen for 20 s after every start. Easiest is to name the Pi once: `sudo hostnamectl set-hostname pultwerk01`, then use **http://pultwerk01.local:8080**. On iPhone, Share → Add to Home Screen makes it an app icon.

## The control page

| Section | What you can do |
|---|---|
| Top | Live picture of the round screen, Prev / Next / Radar / Sleep |
| Screens | Switch each screen on or off, change the order (arrows), set how long each stays; tap a name to show it now |
| Alarm | Up to 8 wake-up alarms: time, days (none = once), label, tone or radio; alarm volume, snooze length, Test, and Snooze / Stop while one rings |
| Display | Brightness (one level all day); night sleep times (03:00 to 09:00 unless changed); Red clock at night (the time in deep red all night at 1 %, instead of going dark); sleep animation (off, 10 or 30 min, all night) and its brightness; 24-hour clock; start-up QR code; retro start-up (with a Play button); announcements that show their screen; CPU temperature alarm (limit, Test button) |
| Gauge | Dial light on/off; what the needle shows (16 choices); sweep test |
| Radar | Centre it on home or any spot (latitude, longitude), and set the range from 5 to 100 nm |
| Retro | Which animations the Retro screen may pick (each with a Play button), CRT look on or off |
| Sound | Mute, volume, quiet hours, which events make a sound (each with a Play button), share-price alert threshold |
| Radio | Play / stop, previous and next station, the radio's own volume; up to 8 favourite stations (tap to play, reorder, remove); search the radio-browser.info directory (Try plays one without adding it); add any stream address |
| Tickers | Up to 8 symbols with labels, in order; one slide each. Tadawul codes end in `.SR` (2222.SR Aramco, 1120.SR Al Rajhi, 7010.SR STC); also BTC-USD, GC=F (gold), EURSAR=X |
| Photos | Upload from the phone (resized to 1440 px on the phone first), delete, tap one to show it now |
| More | Three world clocks, the countdown, location (country and city: the clock, prayer times and method, weather and radar follow it; any town can be searched), refresh data now |

Every change saves at once and shows on the screen within a second. To lock the page, set `password = "..."` under `[web]` in `config.toml` and restart.

## Screens

Photos · Clock · Date · Month calendar · World clocks · Day/month/year progress · Countdown · Hijri date (Umm al-Qura, Arabic month) · Arabic date (weekday, date and Hijri date in Arabic) · Next prayer · Occasions (days to Ramadan, Eid al-Fitr, Arafah, Eid al-Adha, Hijri New Year, Founding Day, National Day; counts Ramadan days during the month) · Share prices · Weather · 3-day forecast · UV index · Wind & humidity · Air quality · Sun · Moon · Retro animations (oscilloscope, plasma, starfield, code rain, bouncing logo, synthwave sunset; one at random each time) · Orbit and Needle stop (games, see below) · Radio (see below) · System (QR code to the page, address, CPU temperature). Radar is on key B.

**Start-up:** every time the app starts (also after an update) it plays a short retro sequence: an old TV switching on, start-up checks with real results (memory, gauge, sound, network, clock), then the logo drops in on a chiptune while the needle sweeps. A key skips it. It does not play while the display is asleep for the night.

**Brightness and sleep:** the screen keeps the brightness set on the page all day; there is no light sensor. At night (03:00 to 09:00 unless changed under Display) it sleeps. **Sleep:** when the display goes to sleep (at night or after a long press on NEXT) it can show dim, slow pixel art first: a sleeping cat, a robot face snoring, the night sky with the real moon phase, a moon in a nightcap, and a breathing standby light, two minutes each, starting with a different one each time. After the time set on the page (10 or 30 minutes, or all night) the screen goes dark. Any key wakes it.

**Orbit:** a game for the two keys. On its screen a demo plays by itself; press B to start. Your ship runs round the ring and rocks fly out from the middle: hold A to move anticlockwise and B to move clockwise. Every rock that gets past is a point, it speeds up every 15 s (the needle shows how fast), and one hit ends it. After a game, B plays again and A moves on. Holding both keys for 3 s quits. While you play, the screens stop rotating and announcements wait. The best score is kept in `orbit.json` next to `settings.json`.

**Needle stop:** a timing game that also moves the real gauge. On its screen a demo plays by itself; press B to start. The needle sweeps across the dial (and the real needle with it) and a green zone lights up: press either key while the needle is in it. Each hit makes the zone smaller and the needle faster; a stop in the bright middle of the zone is PERFECT and counts double. One miss, or 25 s without a press, ends it. The press is judged at the moment the key went down, not on the next frame. After a game, B plays again and A moves on; both keys for 3 s quit. The best score is kept in `needle.json`. The real needle may trail the screen a little at top speed; the screen decides.

**Radio:** internet radio through the speaker. Add favourites on the control page (search by name, city or style, or paste a stream address: MP3, AAC, HLS, `.pls` or `.m3u`). It plays until you stop it, also at night, while the display sleeps and in quiet hours; mute and quiet hours are for event sounds only, and the radio has its own volume. Event sounds (hour, prayer, games, the CPU alarm) play over it while the radio dips. On the Radio screen B plays or stops and holding B goes to the next favourite; the needle swings across the dial to that station's place, like a tuner. The screen shows the station, the song when the station sends it, and a moving level band; when the stream drops it says RECONNECTING and keeps trying (2 s, then longer, up to every 30 s). After a restart (an update) within 10 minutes it plays on. It needs `ffmpeg`: run `bash install.sh` once after updating to this version. For music set `sample_rate = 44100` under `[sound]` in `config.toml` (new installs have it).

**Wake-up alarm:** at its time the display wakes, a pixel sunrise comes up behind the time and the alarm rings, louder over 30 s. It rings at night, in quiet hours and when muted, with its own volume. Press a key to snooze (9 min unless changed), hold one for 1.5 s to stop; holding A also ends a snoozed alarm. After stopping it the display stays awake. Unanswered, it stops after 15 minutes. An alarm with no days rings once and switches itself off. Set to Radio it plays the current favourite, and the tone rings instead if the station is not playing within 12 s. A restart (an update) during the alarm or a snooze carries on with it, and an alarm missed by up to 10 minutes still rings; the state is kept in `wake.json`. There is no clock battery: after a power cut the Pi needs the network to know the time.

**CPU temperature alarm:** the CPU temperature is checked every 5 s. When two readings in a row reach the limit (80 °C unless changed under Display), a flashing red warning screen with a turning hazard ring shows the temperature and a siren sounds every 30 s, also at night and in quiet hours (not when muted). Any key snoozes it for 10 minutes, unless it gets 3 °C hotter. It ends by itself once the CPU is 5 °C under the limit. Test shows it for 10 s.

**Announcements:** when the hour, a prayer time or a price move makes its sound, its screen (clock, that prayer, that ticker) also comes up for 15 s, even when the sound is muted or in quiet hours. Nothing happens for an announcement that is switched off under Sound, while the display sleeps, on the radar, or within a minute of a key press or a change on the page. NEXT closes it early.

Hijri dates and occasions use the Umm al-Qura calendar from aladhan.com (an offline estimate is shown with ≈ until it answers); the real start of Ramadan and the Eids can still move by a day with the moon sighting. Weather, UV, forecast and air quality come from Open-Meteo, prices from Yahoo Finance, aircraft from airplanes.live. None need an account.

## Keys

- **A (NEXT)**: next screen · hold 1.5 s = sleep/wake · in radar = leave radar · skips the start-up · closes an announcement
- **B (RADAR)**: radar on/off (on release, or after holding it 1.5 s)
- **A and B together for 3 s**: a retro animation, also from sleep; again for another one
- **Wake-up alarm ringing**: press a key = snooze · hold one 1.5 s = stop · while snoozed, hold A = stop
- **A and B together for 10 s**: how to connect: on Wi-Fi, the QR code to the control page for a minute (A closes it); with no network, the Wi-Fi setup hotspot
- **CPU alarm showing**: any key snoozes it for 10 minutes
- **On the Orbit screen**: B starts a game; while playing, A and B steer (both for 3 s quits)
- **On the Radio screen**: B plays or stops the radio; hold B for the next favourite
- **On the Needle stop screen**: B starts a game; while playing, either key stops the needle (both for 3 s quits)

## Wiring (BCM numbers, header pins in brackets)

| Part | Connection |
|---|---|
| Screen (SPI0) | SCL → GPIO11 (23), SDA → GPIO10 (19), CS → GPIO8 (24), DC → GPIO25 (22), RST → GPIO24 (18), BL → GPIO12 (32), VCC/GND as on your current wiring, 100 µF across VCC–GND |
| Amp MAX98357A | Vin → 5 V, GND, BCLK → GPIO18 (12), LRC → GPIO19 (35), DIN → GPIO21 (40); speaker on the + / − terminals |
| Servo | signal (orange) → GPIO13 (33), red → 5 V, brown → GND; 1000 µF across 5 V–GND nearby |
| Dial light | GPIO27 (13) → 68 Ω → white LED (long leg) → GND (14) |
| Key A / Key B | GPIO22 (15) / GPIO23 (16) to GND |
| Power | USB-C VBUS → 3 A polyfuse → Pi 5 V (2 or 4); GND → (6). Never also plug the Pi's own micro-USB |

## Checks from the command line

```
cd ~/desk-display/current
~/.venvs/display/bin/python desk_display.py --sound-test     # plays every sound
~/.venvs/display/bin/python desk_display.py --gauge-test     # sweeps the needle
~/.venvs/display/bin/python desk_display.py --preview out/   # renders every screen to PNGs
python3 desk_display.py --demo                               # on a laptop: demo data + the page at http://localhost:8080
aplay -l          # the amp should appear as MAX98357A
```

Stop the service first for the hardware tests: `sudo systemctl stop desk-display@$USER`, then `start` it again.

## Files

`desk_display.py` display, gauge, sound, keys · `settings.py` everything the page can change (saved in `settings.json`) · `web.py` + `web_ui.html` the control page (standard library only) · `wifi_setup.py` + `wifi_ui.html` Wi-Fi setup hotspot · `places.py` countries, cities and town search for the location · `retro.py` the start-up sequence and retro animations · `radio.py` internet radio (ffmpeg decodes, `Sound` mixes it under the tones) · `wake.py` when the wake-up alarms are due · `orbit.py` and `needle.py` the games · `prepare-image.sh` readies a master card · `config.example.toml` template for the Pi's `config.toml` (hardware and location) · `update.sh`, `desk-update.service`, `desk-update.timer` automatic updates · `fonts/` Inter and Noto Kufi Arabic (both SIL Open Font License).
