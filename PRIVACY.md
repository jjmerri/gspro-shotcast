# Shotcast privacy policy

Shotcast is free, open-source software. Pairing your PC with Shotcast Cloud is opt-in.
If you use Shotcast without pairing, nothing is sent to the people who make Shotcast.

## Self-hosted (unpaired)

Self-hosted Shotcast has no accounts, no analytics and no telemetry.

This program will not transfer any information to other networked systems unless specifically
requested by the user or the person installing or operating it. In detail:

**What stays on your PC.** Every shot, round, score and player name goes into the season database
(`season.db`) in Shotcast's folder (`%LOCALAPPDATA%\Shotcast` for the Windows app), with its logs,
backups and screenshots. The stats page is served on this PC only (`127.0.0.1`).

**Update checks (on by default, can be turned off).** The Windows app asks GitHub
(`api.github.com`) every few hours whether there is a newer release, and downloads it from GitHub
if there is. The request carries your IP address and the app's name, as any web request does, and
nothing about your rounds. GitHub's privacy statement applies:
https://docs.github.com/site-policy/privacy-policies/github-general-privacy-statement. Untick
"Check for updates automatically" in the installer, or in the tray menu, to turn it off; "Check
for updates" in the menu still works when you ask.

**Things you switch on.** These are off until you turn them on and give them your own account or
key. When on, they send this:

| Feature | Sent to | What |
|---|---|---|
| The AI booth (`commentary.enabled`) | OpenAI, Anthropic (and Google, if chosen for the voices) | Player names, shot and score data, the league file's context, screenshots of GSPro for the hazard look (`screen.send_images`), and each line to be voiced. Their API terms apply. A fully local setup (Ollama and Kokoro) sends nothing. |
| Jev minimap reads (`minimap.provider: jev`) | TypeSafe | A crop of GSPro's minimap |
| Sharing the stats page (`publish`) and S3 backups (`backup.s3`) | Your own Amazon S3 bucket | The stats page, and copies of the season database |
| The live stream (`live`) | Your own Amazon S3 bucket | Video of GSPro's screen and the PC's sound (the booth's voices too) while a round is on (or when started by hand from the tray), kept for 7 days (`live.keep_days`) so the page can replay whole rounds, with each round's course and players, then deleted (with `keep_days: 0`, deleted as it plays and when it stops). Its setup downloads OBS Studio from GitHub |
| Phone alerts (`notify`) | ntfy.sh (or your ntfy server) | Health messages (for example "screen read failing") |
| Squabbit handicaps (`squabbit`) | Squabbit (Google Firebase) | Your Squabbit login; it reads your league's handicaps and, only if the players say yes on the sim, posts their league scores and closest-to-the-pin marks to the week's card |
| Bookings (`bookings`) | SuperSaaS | Your API key; it reads the sim's bookings. With publishing on, the next two weeks of them (times, type and the booker's name, never an email address) go on the stats page's Schedule tab, `schedule.json` in your bucket (`booking.schedule_days: 0` for none) |
| **Check** / **Send test** next to a key in the app's Settings | That key's service (OpenAI, Anthropic, Google, AWS, ntfy) | The key, to see if it works (only when you click it) |
| Golf news, live scores, course trivia, weather | The news feeds you list, ESPN, Wikipedia, Open-Meteo | Requests for headlines and scores, the course's name, the shed's location |

**Installing.** The Windows installer contains everything. Installing from source (`pip`)
downloads Python packages from PyPI and the spaCy language model and OCR models from
their publishers.

## Shotcast Cloud (when you pair this PC)

**Pairing.** When you start pairing, the app sends the PC's name (its computer name unless you
choose another), the app version and a fingerprint for this install. The fingerprint is a salted
hash made on the PC. The raw machine IDs never leave it. The owner checks the fingerprint and
approves the pairing on the website. Shotcast Cloud then tells the PC the name of the sim it is
paired with.

| Feature | What the paired PC shares with Shotcast Cloud and why |
|---|---|
| Rounds and shots | For stats and replays, the PC uploads each finished or abandoned round from the paired profile. It sends the date, course, player and team names, scorecards, shot measurements, ball paths and what the booth said. It also sends hole layouts and, on request, minimap pictures for replay. Round uploads exclude practice shots taken outside a round. Pairing does not upload your self-hosted database. |
| Leagues and history | The round includes league results and, when known, the league, week and teams the booth thinks it counts for. At a venue, the PC sends a hash of each player's claim code so players can add the round to their accounts. The booth asks for each player's history by name and reads league standings and past seasons for commentary. |
| Live stream | Streaming is off by default. When on air, the PC sends video of GSPro's screen and the PC's sound, including the booth's voices, for the league's Live tab. It sends timestamps for shot impact and when the ball stops. Shotcast Cloud, not the app's `live.keep_days` setting, decides how long it keeps the video. |
| Live chat | With chat on, the booth reads viewers' names and messages from the stream's chat. It sends back the IDs of messages it read on air so viewers can see which were aired. |
| Booth settings | The booth downloads the commentary settings, commentators and voices an admin saves on the website. It does not upload the PC's settings file. |

**AI booth.** The paired booth sends its model prompts to Shotcast Cloud. They can include player
names, shot and score data, league context and chat messages. It sends GSPro screenshots for the
hazard read, minimap crops for the Jev read and the text of each line to be voiced. Shotcast Cloud
sends model requests to OpenAI or through OpenRouter for Anthropic and TypeSafe models. It sends
the text to Google Text-to-Speech for voices. The booth uses no local provider keys.

**Free booth taste.** To limit the free taste to once per PC, the Windows app sends up to three
SHA-256 digests: one each for the board's UUID, the system disk's serial number and Windows'
MachineGuid. The PC hashes each ID separately. The raw IDs never leave it. The app sends these
digests only when it requests a booth pass or a hole ticket. Shotcast Cloud stores only a keyed
hash of each digest (an HMAC made with a server secret) and uses it only to count the free taste.

Shotcast Cloud's own privacy policy governs what the service does with this data, including how
long it keeps video. That policy will be published with the service.

Questions: https://github.com/jjmerri/gspro-shotcast/issues
