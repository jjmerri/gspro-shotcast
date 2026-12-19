# RoundLocker privacy policy

RoundLocker is free, open-source software. Pairing your PC with RoundLocker Cloud is opt-in.
If you use RoundLocker without pairing, it sends nothing to the people who make RoundLocker on its own.
The one exception, in either mode, is a problem report you choose to send (below).

## On your PC, and the services you switch on

Self-hosted RoundLocker has no accounts, no analytics and no telemetry.

This program will not transfer any information to other networked systems unless specifically
requested by the user or the person installing or operating it. In detail:

**What stays on your PC.** Every shot, round, score and player name goes into the season database
(`season.db`) in RoundLocker's folder (`%LOCALAPPDATA%\RoundLocker` for the Windows app), with its logs,
backups and screenshots. The stats page is served on this PC only (`127.0.0.1`).

**Update checks (on by default, can be turned off).** The Windows app asks GitHub
(`api.github.com`) every few hours whether there is a newer release, and downloads it from GitHub
if there is. The request carries your IP address and the app's name, as any web request does, and
nothing about your rounds. GitHub's privacy statement applies:
https://docs.github.com/site-policy/privacy-policies/github-general-privacy-statement. Untick
"Check for updates automatically" in the installer, or under Options in the tray menu, to turn it off; "Check
for updates" in the menu still works when you ask.

**Things you switch on.** These are off until you turn them on and give them your own account or
key. When on, they send this:

| Feature | Sent to | What |
|---|---|---|
| The AI booth (`commentary.enabled`) | The model providers you configure (OpenAI, Anthropic, or OpenRouter and the host it routes to) and the voice you choose (OpenAI, Google or Microsoft Azure) | Player names, shot and score data, the league file's context, viewers' chat messages if live chat is on, screenshots of GSPro for the hazard look (`screen.send_images`), and each line to be voiced. Their API terms apply. A fully local setup (Ollama and Kokoro) sends nothing. |
| Jev minimap reads (`minimap.provider: jev`) | TypeSafe, directly or through OpenRouter | A crop of GSPro's minimap |
| Sharing the stats page (`publish`) and S3 backups (`backup.s3`) | Your own Amazon S3 bucket | The stats page, and copies of the season database |
| The live stream (`live`) | Your own Amazon S3 bucket | What your OBS scene outputs (normally GSPro's screen and the PC's sound, the booth's voices too) while a round is on (or when started by hand from the tray), with each round's course and players, so the page can replay whole rounds. Ordinary replays are deleted after `live.keep_days` (7 by default; 0 deletes as it plays); league replays and highlights can be kept longer, up to the season. `live.local_keep_days` controls the copy on the PC. Its setup downloads OBS Studio from GitHub |
| Live chat on the stats page | Your own Amazon DynamoDB table | Viewers' names and messages |
| Phone alerts for viewers (the stats page's alerts) | The push service of each subscribed browser (Apple, Google, Mozilla) | Encrypted round notifications to the phones that subscribed |
| Phone alerts (`notify`) | ntfy.sh (or your ntfy server) | Health messages (for example "screen read failing") |
| Squabbit handicaps (`squabbit`) | Squabbit (Google Firebase) | Your Squabbit login; it reads your league's handicaps and, only if the players say yes on the sim, posts their league scores and closest-to-the-pin marks to the week's card |
| Bookings (`bookings`) | SuperSaaS | Your API key; it reads the sim's bookings. With publishing on, the next two weeks of them (times, type and the booker's name, never an email address) go on the stats page's Schedule tab, `schedule.json` in your bucket (`booking.schedule_days: 0` for none) |
| **Check** / **Send test** next to a key in the app's Settings | That key's service (OpenAI, Anthropic, OpenRouter, Google, Azure, AWS, ntfy) | The key, to see if it works (only when you click it) |
| Golf news, live scores, course trivia, weather (no key needed) | The news feeds you list, ESPN, Wikipedia, Open-Meteo | Requests for headlines and scores, the course's name, and the sim's coordinates for the weather; the place name can also go into the booth's prompts |

**Problem reports (only when you ask, in either mode).** "Create a problem report" in the tray
saves a ZIP on the PC, then asks before sending it to RoundLocker support. It can contain logs,
screenshots, player names, shot information and a copy of your settings with keys and passwords
removed. Reports are deleted after two weeks.

**Installing.** The Windows installer contains everything. Installing from source (`pip`)
downloads Python packages from PyPI and the spaCy language model and OCR models from
their publishers.

## RoundLocker Cloud (when you pair this PC)

When RoundLocker Cloud is available, you can pair a PC with it. This section covers what a paired PC
sends. Every request to RoundLocker Cloud carries the PC's IP address and the app's version, as any
web request does.

**Pairing.** When you start pairing, the app sends the PC's name (its computer name unless you
choose another) and a fingerprint for this install. The fingerprint is a salted hash made on the
PC, the same each time this install pairs; the raw machine IDs never leave it. The owner checks the
fingerprint and approves the pairing on the website. RoundLocker Cloud then tells the PC the name of
the sim it is paired with.

| Feature | What the paired PC shares with RoundLocker Cloud and why |
|---|---|
| Rounds and shots | For stats and replays, the PC uploads each finished or abandoned round from the paired profile: its identifiers, the date and times, the course and its card (pars, tees, ratings), player and team names, scorecards, every shot assigned to the round (including shots left out of the stats) with its club, lie and launch-monitor measurements, the launch monitor's model, ball paths, and the booth's lines, including ones that may not have aired. It also sends hole layouts and, on request, minimap pictures for replay. Practice taken outside a round isn't sent (an opening shot first recorded as practice can become part of the round), and pairing doesn't upload your self-hosted database. |
| Leagues and history | The round includes league results and, when known, the league, week and teams the booth thinks it counts for. Each round carries a hash of a one-time claim code per player; venues use it so players can add the round to their accounts, and other accounts ignore it. The booth asks for each player's history by name and reads league standings and past seasons for commentary. |
| Live stream | Off by default. When on air, the PC sends what your OBS scene outputs (normally GSPro's screen and the PC's sound, including the booth's voices), for the league's Live tab, with timestamps for each shot's impact and when the ball stops. RoundLocker Cloud, not the app's `live.keep_days` setting, decides how long it keeps the video. |
| Live chat | Chat is on whenever the stream is, unless an admin turns it off on the website. The booth reads viewers' names and messages from the stream's chat and sends back the IDs of the messages it took into account when it spoke, so viewers can see which were aired (a mark doesn't mean that message was quoted). |
| Booth settings | The booth downloads the commentary settings, commentators and voices an admin saves on the website. It doesn't upload the PC's settings file. These settings can turn on golf news, live scores, trivia and weather (below). |

**AI booth.** The paired booth sends its model prompts to RoundLocker Cloud. They can include player
names, shot and score data, league context and chat messages. When the hazard read is on, it also
sends GSPro screenshots; it sends minimap crops for the Jev read and the text of each line to be
voiced. RoundLocker Cloud sends model requests to OpenAI directly or through OpenRouter (which passes
them to OpenAI, Anthropic or TypeSafe), and the text to Google Text-to-Speech for voices. The booth
uses no local provider keys.

**Booth passes and hole tickets.** On every paired Windows PC, on any plan, each booth pass and
hole-ticket request carries up to three SHA-256 digests: one each of the board's UUID, the system
disk's serial number and Windows' MachineGuid. The PC hashes each ID separately, so the raw IDs never
leave it. The digests aren't salted: they stay the same after a reinstall or a new pairing, which is
how the free booth taste stays once per PC, and anyone who already knows one of the raw IDs could
match it. RoundLocker Cloud stores only a keyed hash of each digest (an HMAC made with a server secret),
linked to the paired PC, uses them only for the free taste, and keeps the count after the PC is
unpaired, so reinstalling doesn't start a new taste. A hole-ticket request also carries the round's
id, the hole and the number of players.

**Still sent straight from the PC.** A paired PC still checks GitHub for updates as described
above. If golf news, live scores, trivia or weather are on (they carry over from your own settings
when you pair, and an admin can turn them on in the website's booth settings), the PC fetches them
straight from those services, as in the table above. Your own AI keys, S3 bucket, ntfy, Squabbit
and SuperSaaS aren't used while paired.

**On the PC.** A paired PC keeps its own season file for the paired profile, deletes its booth logs
after 30 days, and drops rounds locally once RoundLocker Cloud has them.

RoundLocker Cloud's own privacy policy governs what the service does with this data, including how
long it keeps video. That policy will be published with the service.

Questions: https://github.com/jjmerri/roundlocker/issues
