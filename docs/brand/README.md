# The Shotcast logo

- **Icon** (`icon.svg`, `icon-1024.png`): a lime golf ball sending two waves out to the upper
  right, on a dark rounded tile. `icon-small.svg` is the version for 24 px and below (the favicon,
  the stats site's header): no dimples, and a bigger ball and bolder waves.
- **Wordmark** (`wordmark-on-dark.*`, `wordmark-on-light.*`): SHOTCAST, its O a dimpled ball in
  the letters' color with two waves going straight up. The letters are Barlow Condensed Bold
  (SIL Open Font License), turned into outlines so the files need no font.

| Color | Use |
| --- | --- |
| `#d4f53c` lime | the icon's ball and waves; the wordmark's waves on dark |
| `#141a17` | the icon's tile |
| `#4a6a00` olive | the wordmark's waves on light |
| `#121715` | the wordmark's letters on light (white on dark) |

The app draws the icon itself (`commentator/tray.py` `_logo`, which also made `icon-1024.png`),
and the stats site has the small icon inline in `commentator/stats_web.html`. Change those too if
the logo changes.
