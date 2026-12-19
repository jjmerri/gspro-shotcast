# The RoundLocker logo

- **Wordmark** (`wordmark-dark.svg`, `wordmark-light.svg`): ROUND in the letters' color, its R
  holding a flag; LOCKER in the accent color, its L a locker with vents. The small capitals are
  Barlow Condensed Bold (`fonts/`, SIL Open Font License), turned into outlines so the files need
  no font.
- **Monogram** (`mark-dark.svg`, `mark-light.svg`): the locker L with the R beside it and a
  jagged flag flying from the R's bowl. `mark-small-*.svg` drops the flag and has two bigger vents.
- **App icon** (`icon.svg`, `icon-small.svg`): the dark monogram on a dark square. Platforms round
  the corners themselves.

**Sizes.** The flag reads at 48 px and up. At 32 px and below (browser tabs, the favicon, the tray)
use the small version, which `png/icon-32.png`, `png/icon-16.png` and the 16/32 px images in
`favicon.ico` already are.

| Color | Use |
| --- | --- |
| `#d4f53c` lime | the accent on dark: the locker L, the flag, LOCKER |
| `#4a6a00` olive | the accent on light |
| `#ffffff` | the R and ROUND on dark |
| `#121715` | the icon's square and the dark background; the R and ROUND on light |
| `#f2f4ef` | the light background |

**Files.** `make.py` writes every file here; change the logo there, not in the SVGs:

    uv run --with fonttools --with brotli --with resvg-py --with pillow python docs/brand/make.py

| File | What it is |
| --- | --- |
| `png/icon-{1024,512,192,180,64,48}.png` | the app icon with the flag |
| `png/icon-{32,16}.png` | the small app icon (no flag) |
| `favicon.ico` | 16 and 32 px small, 48 px with the flag |
| `png/mark-{dark,light}-1024.png` | the monogram on a transparent background |
| `png/wordmark-{dark,light}-2400.png` | the wordmark on a transparent background |

It also writes the app's own copies:

| File | What it is |
| --- | --- |
| `commentator/brand/tray-64.png` | the tray's icon (small version; the tray adds its status light) and the app's windows' icon |
| `commentator/brand/roundlocker.ico` | the Windows icon (installer, shortcuts): 16 to 32 px small, 40 px and up with the flag |
| `commentator/stats_app/icons/icon-{192,512}.png`, `apple-touch-icon.png` | the stats page's home-screen icons |
| `commentator/stats_app/icons/icon-maskable-512.png` | the same with more room around the monogram, for Android's masks |

The stats page's header logo, favicon and share-card logo (`commentator/stats_web.html`) are
`icon-small.svg` written into the page by hand (its corners rounded); change them with it.
