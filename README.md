![Home](docs/screenshots/home.png)

This app is in somewhat early development - expect bugs and breaking changes. **[Feedback is appreciated](https://github.com/Elias8832/AnimeHub/issues)**
# AnimeHub

Everything you need to watch anime in one app:

- Desktop/Android (any phone as a remote)

- Files/Online (with [ani-cli](https://github.com/pystardust/ani-cli))

- AniList/MyAnimeList

- mpv pre-configured/own configuration

- Browse/Calendar/Journal

- VPN warnings

# **[See screenshots](#screenshots)**

## Install

### Unstable/Stable Versions

**Select in Releases**

- ***Stable*** is more ***tested***
- ***Unstable*** has the ***newest*** features, but is likelier to ***break***

- [Linux](#linux)
- [Windows](#windows)
- [Android](#android)

## Linux

**Required (Git and AppImage)**:
- Python 3.9+ (often preinstalled)
- Chromium-family browser (Chrome, Brave, Edge, Helium, Chromium)

**Git** (needs rust/cargo):

1. Open terminal and paste this:

```sh
git clone https://github.com/Elias8832/AnimeHub.git
cd AnimeHub/desktop
cargo build --release
./install.sh
```

2. Installed, open it like any other app

**AppImage:**

1. **Download** `AnimeHub-x86_64.AppImage` from the [Releases page](https://github.com/Elias8832/AnimeHub/releases)
2. Open terminal and paste this

```sh
cd ~/Downloads
chmod +x AnimeHub-x86_64.AppImage
./AnimeHub-x86_64.AppImage
```

3. Installed, **BUT** apps like [GearLever](https://flathub.org/apps/it.mijorus.gearlever) are suggested to make it appear in searches and app lists

## Windows

1. **Download** `AnimeHub-windows-x64.zip` from the [Releases page](https://github.com/Elias8832/AnimeHub/releases)
2. **Unzip** it anywhere
3. **Windows will warn you that the app is dangerous on the next step**, that is not true, I am just not willing to pay $100
4. **Double-click** `AnimeHub.exe` 
5. **Click** "More info"
6. **Click** "Run anyway"
7. Installed, open it like any other app

> **Note (v0.6 and older):** If Windows says `VCRUNTIME140.dll was not found`, use the **Unstable** release instead, or install the [Microsoft Visual C++ Redistributable (X64)](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist).

## Android

**Important**, following install will be different for everybody and on some phones specific security settings will need to be turned off, but something like this:

**Required**
- **Termux** for online episodes (download from **[F-Droid](https://f-droid.org/packages/com.termux/)**, the Play Store version is too old, install is similar to AnimeHub). To also download episodes to the phone, run `pkg install -y python-yt-dlp ffmpeg && termux-setup-storage` in Termux (or use the Install button in Settings → Online episodes) and allow file access in Settings → Library.

1. **Download** `AnimeHub-android.apk` from the [Releases page](https://github.com/Elias8832/AnimeHub/releases)
2. **Open** it
3. **Click** through any warnings
4. **Click** Install
5. Installed, open it like any other app

## Your files

One folder per show. AnimeHub finds seasons, movies and episode numbers by itself, and never renames or moves anything.

- [How to name folders](#library-folders)

## Privacy

- Open source
- No tracking
- No accounts
- No ads
- Everything is yours
- Everything stays with you
- VPN warning before online episodes
  
- [In detail](#privacy-expanded)

## AI-notice

- AnimeHub was made with a lot of care, time and passion, but it has to be noted that I would not have made this app without LLMs. I want to make clear that the usage of LLMs in this project:

- ***DID NOT***  steal anyone's job
- ***WASN'T***  specifically told to copy anything
- ***DID NOT***  create artwork or similar

- I solely used it for turning ***MY IDEAS*** into reality, over more than a month, and I want to continue refining it and adding new features, especially if people are interested

## Library-Folders

One folder per show. Seasons, extras and movies get their own folders inside it, or the files sit right in the show folder.

```
Anime/
├── Jujutsu Kaisen/
│   ├── Season 1/
│   │   ├── Jujutsu Kaisen - S01E01.mkv
│   │   └── Jujutsu Kaisen - S01E02.mkv
│   ├── Season 2/
│   ├── Specials/
│   └── Movies/
└── Chainsaw Man/
    ├── Chainsaw Man - 01.mkv
    └── Chainsaw Man - 02.mkv
```

- **Seasons:** `Season 1` or `Part 1`
- **Extras:** `Specials` or `OVA`
- **Movies:** `Movies`
- **Episode numbers:** names like `S01E05`, `E05`, `Episode 5` or `Title - 05`

## Privacy-Expanded

### Internet:
- [AniList](https://anilist.co): info, art, your list.
- [ani.zip](https://api.ani.zip): episode titles and pictures.
- Crunchyroll's and TheTVDB's image servers: the episode pictures themselves, at the links AniList and ani.zip give.
- [MyAnimeList](https://myanimelist.net): your list, only if you connect it.
- [AniSkip](https://aniskip.com): only if you turn it on, skipping times
- Discord: only if you turn it on. The Discord app on your PC gets the show, episode, cover link and time left while you play, and shows them to your friends. 18+ shows and shows without an AniList match are never sent.
- YouTube/Dailymotion: a show's trailer picture, if it has a trailer. Trailers and "watch on" links open in your browser only on your click.

### GitHub

- The list of all anime titles, for typo-proof search. On your first AniList search, then every two weeks. 6 MB (62 MB on Windows).
- Getting or updating ani-cli.
- Checking for new versions of AnimeHub and ani-cli: on a click, or once a day if you say yes. You can allow this only while a VPN is on.

### Windows-setup

- on your click, [Scoop](https://scoop.sh) and the programs it installs.

### Online-episodes

- Are handled solely through ani-cli, AnimeHub does not contain any code for scraping, or similar! The app warns you when no VPN is on. Without a click, it contacts the site only while a VPN is on: to link a show, refresh its episode list, get the next episode ready, or download new episodes of a show you turned that on for. To allow these without a VPN, turn off _Ask before online episodes and downloads_ in Settings → Online & VPN (on a phone: _Online episodes and downloads_ in Privacy & VPN); this also stops the warning.
- Seek bar previews of a part that isn't loaded yet: a second mpv asks the same site for that moment. Set _Seek bar preview_ in Settings → Player to _On disk only_ or _Off_ to stop this.

### Phone-sync

- The Android app talks straight to the PC you paired it with, over your own network. No server in between, and nothing about the sync goes to AniList.
- When the PC uses a system HTTP(S) proxy, the phone stream relay sends requests through that proxy; the stream host is still checked before sending, though DNS-rebinding IP pinning cannot apply behind a proxy.

## Streaming/downloading/hosting/etc.-notice

- AnimeHub **contains no streaming, downloading or hosting of anime**, and no provider code.
- It plays files you already own and gets info and artwork from AniList.
- Online episodes and downloads are done by your own ani-cli, with your yt-dlp and ffmpeg. It finds the video; AnimeHub starts it and mpv, and never searches a video site itself. When you watch an online episode on a phone or in the Android app, AnimeHub loads the video from the address ani-cli found and passes it on to the player.

## License

GPL-3.0. See [LICENSE](LICENSE).

## Credits

- Info, artwork, airing times, recommendations, Browse, people and studios from [AniList](https://anilist.co). Unofficial; not affiliated with AniList.
- AnimeHub is a player for your files, not a list or tracking service. Your list lives on AniList or MyAnimeList.
- MyAnimeList lists, progress and scores through the [MyAnimeList API](https://myanimelist.net/apiconfig/references/api/v2). Unofficial; not affiliated with MyAnimeList.
- AniList data is kept on your PC only to show it, never as a backup. Free and non-commercial, following the [AniList API terms](https://docs.anilist.co/guide/terms-of-use).
- Typo-proof search uses the [anime-offline-database](https://github.com/manami-project/anime-offline-database) by manami-project, under the [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) / [DbCL 1.0](https://opendatacommons.org/licenses/dbcl/1-0/). Only its titles and AniList links are kept.
- Playback by [mpv](https://mpv.io). Seek bar previews build on [thumbfast](https://github.com/po5/thumbfast) by po5, so `mpv/player-thumb.lua` is under the MPL 2.0 (text in `mpv/LICENSE-thumbfast.txt`).
- Sharper video by [Anime4K](https://github.com/bloc97/Anime4K) (bloc97), MIT licence (text in `mpv/shaders/LICENSE-anime4k.txt`).
- The phone player streams with [hls.js](https://github.com/video-dev/hls.js), Apache 2.0 (text in `web/vendor/`).
- Online episodes and downloads by your own [ani-cli](https://github.com/pystardust/ani-cli).
- The Android app runs the same Python code through [Chaquopy](https://chaquo.com/chaquopy/) (MIT) and starts ani-cli through [Termux](https://termux.dev). Python's and Chaquopy's licence texts ship inside the app.
- The Windows package bundles Python's embeddable build (PSF licence, `app/bundled/LICENSE-python.txt`) and Mozilla's CA root certificates from [certifi](https://github.com/certifi/python-certifi) (MPL 2.0, `app/bundled/LICENSE-certifi.txt`).
- Sharper banners by [Upscayl](https://upscayl.org), if you install it.
- Playlist icons: [Lucide](https://lucide.dev), ISC licence (text in `web/icons/LICENSE-lucide.txt`).
- Small icons on a PC: [Heroicons](https://heroicons.com) 16 px, MIT licence (text in `web/icons/LICENSE-heroicons.txt`).
- Fonts: [Hanken Grotesk](https://github.com/marcologous/hanken-grotesk), [Inter](https://github.com/rsms/inter) (its digits), [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), [Barlow Condensed](https://github.com/jpt/barlow), [Lexend](https://github.com/googlefonts/lexend) and [Atkinson Hyperlegible](https://github.com/google/fonts/tree/main/ofl/atkinsonhyperlegible), all under the SIL Open Font License 1.1 (licence texts in `web/fonts/`). `mpv/fonts/` holds the same fonts as plain TTF files for the player's controls and subtitles.

## Screenshots

![Show](docs/screenshots/show.png)

![Library](docs/screenshots/library.png)

![Browse](docs/screenshots/browse.png)

![Playlists](docs/screenshots/playlists.png)

![The Android app](docs/screenshots/android.png)

# [To the Top](#animehub)
