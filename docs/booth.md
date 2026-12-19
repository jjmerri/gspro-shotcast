[← README](../README.md)

# The booth

## How a shot sounds

1. **Pre-shot.** When the player box settles on a new shot, three calls fire at once: a spoken
   setup line (`live`; only when the shot wins its `commentary.preshot_rate` roll, which is made
   first so a line that won't air is never written), a hazard read off the minimap (`preshot`, vision; or Jev with
   `minimap.provider: jev`, which runs first and also hands its hazards and yardages to the
   setup line and branches as facts; on a putt, `putt_read.enabled` instead reads the break and
   slope from the drift of GSPro's green-grid dots over a quick burst of frames), and the full set of
   pre-written branches (`flight`): a mid-flight line for on-target / short / long / left /
   right / toward-water, and a resting-lie reaction for every finish (fairway, green, each
   rough severity, sand, pine straw, leaves, bare ground, rocks, cart path,
   structure, water). A putt gets holed / short /
   past instead, plus a "gimme" line from `commentary.gimme_lag_feet` (30 ft) or longer, which
   always plays when the lag stops inside the gimme circle. From hole
   `commentary.round_form_after_holes` (3; 0 turns it off) the setup line also gets the round so far
   as a stat sheet: putts holed by length, approach leaves by distance, greens, fairways, driving,
   scrambling, birdie looks, each beside the player's season figure. It's optional colour; the booth
   picks a pattern if one is worth saying. Once it uses one, the sheet rests for two holes, and
   it's told which angles it already used this round and leaned on in the player's last few rounds
   (`form_mentions` in the database), so it doesn't settle into a refrain. Length is judged only
   against the player's own game: once a player has 5 drives (tee shots with 250+ yards to the pin)
   or 5 full swings with a club in the season, the setup and the reaction get their usual length and
   how this shot compared. Without that, the booth is told not to call a shot short or long at all.
2. **Impact.** No model call. Code projects carry against the pin and the drift off the aimed
   line, where GSPro's flight (`ball_flight.py`) lands the ball from its start line and spin axis. The launch monitor's carry is first scaled to what GSPro will allow: a course
   baseline (the course's altitude) times a per-lie penalty by carry and launch angle (built
   in, from GSPro's code and the league's shots). Pin elevation from the player-box arrow
   adjusts the distance it plays; wind is ignored. Keep GSPro's CARRY (raw) and CARRY (game)
   tiles visible: a shot whose carry comes out more than 5% off the prediction is logged as a
   `carry check`, to compare with GSPro's code. The code then picks
   the matching flight branch and speaks it, cutting off anything still playing. A ball headed
   for water gets the in-flight tease the instant the log shows it is wet.
3. **Landing.** The screen isn't followed. GSPro writes each stroke to its round file
   (`currentRound.dat`) in the frame the ball comes to rest, in every course mode including
   practice. The booth waits for the stroke with this shot's ball speed and player, and takes its
   lie, carry, total, distance to the pin, penalty and drop for the reaction. The wait ends early
   when another ball is struck, GSPro's or the booth's round ends, or after 120 s; then the
   reaction names no lie or numbers. Offline and raw carry, which the file doesn't have, are read
   off the tiles at the next setup.
   A ball that GSPro's log says hit foliage in flight (`Leaves hitTime`) gets a reaction fact. GSPro
   doesn't say whether it was a tree or a bush, so `flight.py` models the height at the first hit from
   the launch numbers (GSPro's flight, `ball_flight.py`, where they're all there): under 10 ft is a bush or low branches, 10-20 ft a big bush or a tree's low
   branches, 20-30 ft the branches of a tree, higher is high up in a tree, and a hit after the modelled
   landing is the ball running into the trees as it came down. A first bounce off wood (the bounce line's
   `material TVGwood`) is taken as a tree trunk or branch, rising or falling, unless the ball met it at ground
   level: GSPro's carry (which ends at that first contact) at least 70% of the full carry, about where
   it would have landed anyway, is a bridge, steps or a wall. Leaves on the same shot, or no carry read,
   keep it a tree. Its shortened carry isn't checked against the carry model (`shots.tree_hits`).
   GSPro logs foliage hits at launch, each with its time into the flight, so a hit that cost at least
   15% of the ball's speed is also called in flight, timed to the moment the ball reaches the
   branches (a stock line, no model call). That call replaces the planned flight line. A trunk isn't
   called in flight: only the carry, read once the ball stops, tells it from a bridge.

**Voices.** Lines are voiced as soon as they're written, several at once, and played in order. A
cloud voice streams: a line starts playing once `tts.stream_prebuffer_seconds` (0.3) of audio has
arrived (under a second) while the rest downloads; the stream comes in uneven bursts, and the head
start keeps the voice from breaking up. Cloud voice requests sometimes stall and send nothing at all, so one with no audio after
`tts.first_audio_timeout_seconds` (1.0) gets `tts.retries` (2) more sent alongside it, and the first
to start is played. With `tts.stream: false` whole clips are fetched instead, and a request still
unanswered after `tts.hedge_after_seconds` (2.5) gets another sent alongside it.
Consecutive lines get a short pause, `tts.turn_gap_seconds` (0.4) when the other commentator
takes over and `tts.line_gap_seconds` (0.15) when the same one carries on, so an exchange doesn't
sound rapid-fire. It only tops up the silence since the last line ended: a line after a longer
quiet spell (a mid-flight call) starts at once, and an interrupt skips it.

Only what airs is voiced (`tts.prevoice: false`, the default): the flight call is voiced at impact,
the result call when the ball stops, and the wrap and asides as they play. Their text is
still written ahead, so there's no model wait. `tts.prevoice: true` voices every possible flight and
result call at setup, and every wrap branch, so they play with no voicing wait, but
most of that audio is never played (about 80% of the voice bill). A local voice (Kokoro) always
voices ahead, since it's free and slow on CPU. Every line has a deadline (a flight call
must start a second before the ball's modelled touchdown, its hang time by GSPro's flight
shortened for the lie, or within `tts.flight_audio_deadline_seconds` of impact for a shot that can't
be flown; any other on-demand line within
`tts.live_deadline_seconds`); one that misses it is dropped, along with the replies to it, never
played late.

Every line passes a checker (`grounding.py`) before it is spoken: numbers must come from the
facts, nothing may claim where a ball still in the air will land, and course features need a
screenshot to back them up.

## Club throws

GSPro's Shift+C has the golfer hurl the club. GSPro logs nothing about it, so the booth watches the
keyboard instead (Windows only; `commentary.club_throws`, which the web settings can change
mid-session): Shift+C pressed while GSPro's own window is in front, with no other letter, digit or
space typed within a second either side, so a capital C typed into a name doesn't count. GSPro throws
one club at a time, at most every 5 seconds, so presses closer together than that are one throw.

Only during a live round, on air, and not in practice mode or on the range, and one line a hole at
most (every throw still counts toward a player's tally for the round). A ball still in the air is
called first. The throw belongs to GSPro's active player when it was pressed: the slot its log has up,
else the player box on screen, else nobody in particular. The live model gets a focused set of facts,
not the round's whole stat sheet: the throw (and whether it's a repeat this round), that player's last
shot and how it ended (the water and out of bounds included; the booth's call on it is in the recent
lines it already gets) or that they haven't struck a ball yet, the hole's par, the round score before
this hole and the standing. The line waits a few seconds for a quiet booth and is dropped if the next
ball is struck first.

## Asides: news, scores and course trivia

On an ordinary shot the booth would otherwise pass on, it sometimes drifts into a two-line side
conversation instead. Each one is written ahead by the news model (`llm.news`, else the closer's), so it plays
with no model wait. They all share one budget: at most one every three holes, never
on the first hole or the last two, and only after an ordinary shot, so the round's own calls come first.

- **Live scores** (`scores`): a tour leaderboard and your local teams. Which holes get a check-in is
  decided at round start, and only if something is live, just finished or on later tonight. The scores
  themselves are fetched as that hole starts and the check-in is written then, so it's minutes old on
  air; one that hasn't found a quiet moment within `max_age_minutes` is dropped. If another aside
  aired too recently for it to play, the check-in moves to the first hole it can. A game the booth
  already mentioned comes back only as an update, once its score has moved.
- **Course trivia** (`trivia`): a bit of the real course's history from its Wikipedia article, plus
  the description and style tags in the course's GSPro listing when it has them. A story
  about one hole (the Road Hole, the island green) waits for that hole, even late in the round. What
  aired is remembered, so a course played again gets different stories.
- **Golf news** (`news`): a real headline from the feed, told as of when it came out ("over the
  weekend"), not as breaking news. Stories older than `news.max_age_days` (3) are left out. A story
  that suits a moment in a round — a long drive, a ball in trouble, a birdie just posted, the turn —
  is held back and played on that moment, opening with a line that bridges into it instead of its
  own. Prep waits a few seconds for the round start to settle, and stops if the round is replaced,
  so a false start costs nothing.

With more than one on, they're one bucket: when an ordinary shot gets an aside (`news.banter_rate`),
it's picked at random from those ready. Only as many are written as the round has room for — on an
18 with all three on, that is one news aside, two trivia and two check-ins — so the booth isn't
paying its dearest model for asides nobody will hear.

## Models and voices

**Paired with RoundLocker Cloud:** the PC sends a role (such as `flight` or `opener`), not a provider
or model name, to the AI proxy on the pairing's own host. The account's preset chooses the model.
Minimap images travel together for each side read, and speech streams back as it is generated,
using the booth's `tts.google_voices`. No local provider keys or voice fallbacks are used.

No hole is charged until GSPro's round file or shot log confirms a recorded stroke on that hole.
Starting a round and quitting without an accepted stroke costs nothing. On the first tee the
booth skips pre-shot commentary and minimap reads. The opener airs once, after the first drive
has earned the opening hole's ticket. Between holes, the wrap, the next tee's setup and minimap,
and the final sign-off use the last admitted hole's ticket; a changed banner doesn't buy a hole.
If the previous ticket expires or is refused between holes, the
booth waits for confirmed play rather than buying another hour for the old hole.
The ticket counts people playing from the round roster. A scramble
team on one GSPro profile counts as both partners. If a newcomer can't be admitted, the tray says so and
commentary continues on the existing ticket. If the hole itself is refused, or its call limit
requires more than a minute's wait, the tray explains why the booth is quiet. A per-minute rate
limit drops only the affected call. Shots still record.

If the PC can't check the booth at startup, it records and retries in the background. An account
without a booth is checked again about every five minutes; commentary can start without a restart.
Lite omits the Jev minimap, pre-shot vision and news calls. A hole keeps its admitted preset even
if the account changes presets before the next tee. Replays do not spend the account's allowance.

**Self-hosted (unpaired):** the booth itself always runs on the sim PC; the models and voices it calls can be cloud APIs
(the default) or run on the PC itself. Everything swappable lives behind one config setting, so
the same code runs fully cloud, hybrid, or fully local. `config.example.yaml` ships a **per-call
model mix**: each kind of call gets the model that fits its latency and quality budget, and it
needs an OpenAI and an Anthropic API key (an Anthropic key alone works too; see
[Choosing a setup](#choosing-a-setup)). Audio generation (TTS), not the text calls, is the
real cost.

| Call | Default model | Why |
|---|---|---|
| `live` (reactions, segments) | `gpt-6-luna`, effort none, service_tier fast | Matches Sonnet speed/quality here for a fraction of the cost |
| `flight` (pre-built flight + result branches) | `gpt-6-luna`, effort none, fast, max_tokens 900 | One reply holds ~7 flight + ~10 result lines; needs room so the JSON never truncates |
| `preshot` (hazard read, vision) | `claude-haiku-5-5`, vision, max_tokens 900 | Reads the hole minimap for hazards; cheaper and better at it than 4.5 |
| `minimap` (optional, `provider: jev`) | TypeSafe `jev-latest` (+ `jev-preview` to find the ball and pin) | Reads the minimap in ~0.3 s: water, red-lined penalty areas with no water in them, out of bounds and bunkers left/right of the line to the pin, water to carry, front/back of the green, and bunkers measured off the map's scale (code finds sand-coloured patches near the line, Jev confirms each is a bunker, not a beach or roof), trees near the line and any tree right in the way, which side of the green the pin is on, and doglegs from the tee. Answers below `threshold` (bunkers: `sand_threshold`) are dropped. A side's trouble flight line may then name that side's hazard, and plays only when that hazard is in play. Needs `.[jev]` and `TYPESAFE_API_KEY`. Falls back to `preshot` |
| `opener` | `gpt-6.2-sol`, effort low, service_tier fast | Raced against the course load, so a fast model (~1.9 s, faster than Sonnet 5.5 and it keeps the rules better). At most `opener_max_lines` (3) lines of up to `opener_max_words` (25) words |
| `closer` | `gpt-6.2-sol`, effort low, service_tier default, max_tokens 2000 | One call at round end, once the final score is known; it's written while the last hole's wrap airs, so most of its latency is hidden. Also writes the news, trivia and score asides and the recap. Sol beat Opus 5.5 here in a blind test at about a fifth of the cost. Its lines may run to `closer_max_words` (40) rather than a live call's 18 |
| `chat` | `gpt-6.2-sol`, effort low, service_tier fast, max_tokens 700 | The booth's takes on the live chat; written ahead of the gap it airs in |
| Voices (`tts`) | OpenAI `gpt-4o-mini-tts` (`fable` / `ballad`) | The dominant cost; see [Cost](#cost) |

### Choosing a setup

Four setups, from best to cheapest. Each is a few `provider`/`model` lines in `config.yaml`, so
you can start with one and switch later. The tray's **Set up the AI booth...** writes them for you
(the default, OpenAI only, Claude only, OpenRouter with OpenAI, or Ollama for the text; OpenAI, Google, Azure
or, from source, Kokoro for the voices), keeping the old `config.yaml` as `config.before-setup.yaml.bak`,
and **Test the booth...** checks the result end to end.

| Setup | Keys in `.env` | Per round | Trade-offs |
|---|---|---|---|
| **Quality and speed** (what the author runs): the default mix above plus `minimap.provider: jev` | OpenAI, Anthropic, TypeSafe | ~$0.40-0.60 plus Jev | Fastest calls and the most expressive voices. Jev reads the minimap in ~0.3 s instead of ~4 s, and adds water carries, green front/back and bunker yardages for sharper setup lines. Three accounts and the highest bill; `service_tier: fast` roughly doubles the (small) GPT token cost for steadier latency |
| **Default** (`config.example.yaml` as shipped) | OpenAI, Anthropic | ~$0.40-0.60 | Same calls and voices; Claude reads hazards off a screenshot, slower and less detailed than Jev |
| **One key: Claude + local voices** (the commented "one key" block, plus `tts.provider: kokoro`) | Anthropic | text calls only | One account, and no voice bill, which is most of the default's cost. Kokoro voices are plainer (no delivery direction) and run on the PC's CPU next to GSPro. Claude Haiku on the fast calls kept every deadline in a scripted test round (flight branches ~2-3 s, mid-flight lines ~1 s); it hasn't had the default's live mileage |
| **Fully local**: Ollama (`qwen3:8b`) + Kokoro | none | $0 | Nothing leaves the PC, but slower and plainer on a typical sim PC; a vision model for the hazard read needs ~8-10 GB of free VRAM next to GSPro, or go without it |

**OpenRouter** (`provider: openrouter`, `OPENROUTER_API_KEY`) can serve any of the text calls,
from any vendor, on one key and one bill: see the commented OpenRouter block in
`config.example.yaml`. `model` is OpenRouter's `vendor/model` id, and the optional `openrouter`
setting is its provider routing object, sent as is (e.g. `{order: [anthropic], allow_fallbacks:
false}` to keep a Claude model on Anthropic's own servers; `require_parameters: true` to skip hosts
that can't do strict JSON output). `effort` goes out as OpenRouter's `reasoning.effort`;
`service_tier` only when set. Usage rows record what OpenRouter billed (with your own provider key
in OpenRouter, its fee plus what the provider charged). OpenAI models there sometimes run on past
their JSON reply; the client keeps just the first JSON value. Keep `gpt-6-luna` (live, flight) on
direct OpenAI: at `effort: none` it writes each answer twice through OpenRouter, so those calls cost
about double and run ~0.3 s slower (the block in `config.example.yaml` keeps them there). It doesn't cover the voices (OpenAI,
Google and Azure keep their own keys). The Jev minimap read can go through OpenRouter's System One
API too: `minimap.via: openrouter` uses `OPENROUTER_API_KEY` instead of `TYPESAFE_API_KEY`, and
a `jev-preview` box model is asked as `jev-latest` there (OpenRouter has no `jev-preview`).

The voices are where the money goes, so the "one key" setup is the cheap cloud option, and it
is the least to sign up for. Keeping OpenAI for voices only (Claude for the text) works too: put
just the `tts` block back on `openai`.

**Google voices** (`tts.provider: google`, `GOOGLE_TTS_API_KEY`) are another cloud option: Chirp 3
HD voices (`tts.google_voices`; British Iapetus and American Orus by default), streamed with about
0.2 s to first audio. Google bills $30 per million characters after the first million each month.
A two-player nine-hole round airs about 14,300 characters (a solo one about 8,300) with only what
airs voiced, so the free million covers about 70 two-player rounds a month (about 120 solo), then
about $0.43 a two-player round. `tts.prevoice: true` voices about 64,000 characters a round, so
the free tier lasts about 15 rounds.
There's no delivery direction, so `openai_instructions` don't apply. Create a Google Cloud project
with billing on, enable the Cloud Text-to-Speech API, and make an API key restricted to it.

**Azure voices** (`tts.provider: azure`, `AZURE_SPEECH_KEY`, `tts.azure_region`) are Microsoft's
neural voices (`tts.azure_voices`; British Ryan and American Andrew by default), streamed with
about 0.2 s to first audio. The free F0 tier gives 0.5M characters a month and then stops serving
until the next month (it can't be billed); the paid S0 tier bills $15 per million. On a big moment
the play-by-play voice speaks in a `cheerful` style (`tts.azure_styles`, `tts.azure_style_degree`);
Andrew has no styles, so the colour voice stays plain. Use the standard voices, not the "HD" ones,
which bill on a separate, pricier meter. Create a Speech resource in the Azure portal and copy its key
and region. Azure voices don't switch language with `commentary.language`.

### Voice fallbacks

One voice provider (`tts.provider` alone) is used for everything, as before; so is a local or
print-only one (`kokoro`, `console`, or `--console`) whatever `tts.fallback` says. To stretch the free
allowances, list more under `tts.fallback`:

```yaml
tts:
  provider: google     # first choice
  fallback: [azure]    # when Google's free allowance can't cover the next round
  # paid: google       # once every free allowance is spent (unset: tts.provider)
```

How it picks:

- **Once per round, at the round's start.** The round's characters are estimated as holes x players
  x characters per player-hole (the p90 of this booth's own rounds once it has five, logged as
  `tts_round` rows in `logs/usage.jsonl`; `tts.chars_per_player_hole`, 1,500, until then). The first
  provider in `provider`, then `fallback` order whose free characters left this month cover the
  estimate is used for the whole round, so the voices never change mid-round. When none can, the
  `paid` provider is used.
- **Free characters left** are `tts.free_chars` (Google 1M, Azure 0.5M) less `tts.free_margin`
  (10%, so Google is left at 900k) less what the usage log shows was sent this month (every request,
  retries included, so it errs high). A provider not in `free_chars` (OpenAI) has no allowance and is
  never passed over. Google's month turns over at midnight US Pacific time, Azure's at midnight UTC.
- **A slow or throttled request** is retried on the same provider and the line is dropped if it
  misses its moment, exactly as with one provider: the voice never changes because of a hiccup.
- **A provider that says its allowance is spent** (Azure's F0 tier answering 403) hands the rest of
  the round to the `paid` provider (the one mid-round voice change) and isn't picked again that month.
  If it's the paid provider itself, its lines fail.
- **Counting is local**: Google never says its free tier is spent, it just starts billing, so the
  booth counts from its own log. Deleting `logs/usage.jsonl` resets the count; a booth on another PC
  with the same key isn't seen. The Google Cloud console's billing report is the real tally.

The log says which voice each round got, e.g. `Voice switched google -> azure for this round (needs
~54,000 chars: 18 holes x 2 players x 1500; free left: google 30,000 chars, azure 450,000 chars)`.
Every provider listed needs its key in `.env`; the booth won't start without them.

### Commentary tone

Set `commentary.tone` in `config.yaml` or **Settings > Booth > Tone** in the tray.
`broadcast` (the default) keeps the friendly TV booth. `roast` lets the commentators go after
bad shots and club choices without swearing or making it personal. Neither changes chat
moderation. A paired booth takes up a tone saved in its cloud settings at startup or
between rounds, never mid-round.

### Languages

`commentary.language` (the tray's Settings > Booth > Language) sets what the booth speaks: `en`
English (the default), `fr` French, `es` Spanish, `de` German, `it` Italian, `pt` Portuguese or `nl`
Dutch. The models still get English instructions and facts and answer in that language.

- **Google voices** switch to the same Chirp 3 HD voice in that language (`fr-FR-Chirp3-HD-Iapetus`,
  and `pt-BR` for Portuguese). A voice set in `tts.google_voices` for another language is kept as is.
- **OpenAI voices** speak any language; their delivery instructions get a line asking for a native
  accent. Kokoro (`tts.provider: kokoro`) only speaks English here, so another language needs the
  Google or OpenAI voices.
- **Names** are respelled from the league file's `pronunciations` exactly as written, so spell them
  for that language's voice.
- **Checks:** the code that catches a wrong line (a number or score the facts don't give, a result
  called before the ball lands, a reused phrase) mostly reads English words. In another language it
  still catches wrong digits, but lets most other mistakes through, so expect more of them on air.
- The stats page, the tray and the logs stay in English.

### Canned lines

`canned` in `config.yaml` (the tray's Settings > Booth > Canned lines) takes lines from a pack of
pre-written commentary instead of the model: no model cost per line, and a personality of its own.
The booth picks a line written for the moment (a long birdie putt that drops, a drive into the
rough, a bogey with a par five next) and doesn't repeat it until most of that moment's lines have aired
(`packs/played.json` remembers across sessions).

- **Presets:** `best` writes every line live (the default). `cheaper` takes the busiest, most formulaic
  lines from the pack: the calls in the air, the instant results, the between-holes wraps and the
  asides (filler talk in place of news and trivia). `cheapest` takes everything from the pack and
  makes no model calls at all: no news, trivia, live score or chat takes either. `custom` takes the
  line types listed in `canned.custom`: `flight`, `reactions`, `preshot`, `shot`, `segment`,
  `opener`, `closer`, `banter`.
- **Packs:** `broadcast`, `roast` or `adult` (an adults-only booth: swearing welcome). A pack is one
  zip, `packs/en-<pack>.zip` (about 500 MB), which the tray downloads once canned lines are on (and
  again when a newer version is published), showing its progress in the tray tooltip; until it's in,
  its line types stay live (with `cheapest` and no model key, the booth is quiet till then). A stopped download carries on
  where it left off.
  Packs are English only: with another `commentary.language`, every line stays live.
- **Voices:** `voice: pack` plays the pack's own recordings, which cost nothing but never say a name,
  a club or a distance ("the player", "that putt"). `voice: live` has the booth's voices (`tts`) read
  the pack's words with the names, distances and course filled in, at the usual voice cost. The pack's
  voices are its own two commentators, not the booth's, so a mixed booth (some lines live) switches
  voices between them; with `voice: live`, it doesn't. A few stock lines (a ball into the trees)
  are always in the booth's voices.
- **What's lost:** a canned line knows the moment, not the round: no streaks, no league standings,
  no callbacks to an earlier hole, no course knowledge. A notable shot the pack has nothing for goes
  quiet rather than calling the model. The opener and closer name the players and course only with
  `voice: live`.

## Cost

With the default cloud setup, expect roughly (measured on real rounds):

| Round | Voices | Text models | Total |
|---|---|---|---|
| 18 holes, 1 player | ~$0.25 | ~$0.15 | **~$0.40** |
| 18 holes, 2 players | ~$0.40 | ~$0.20 | **~$0.60** |

Voices scale with the number of shots, so higher scores mean more cost. Only what airs is voiced;
with `tts.prevoice: true` every possible call is voiced ahead and the voice column is about four times
higher (the voice figures above are scaled from rounds measured that way). These are estimates from the booth's own
logging, at the providers' prices when it was written; check current pricing.

Keeping spend in check:

- **Set a monthly spending limit** in each provider's console (OpenAI, Anthropic) before you start.
  A bug or a booth left running then can't run up a surprise bill.
- **Click the ON AIR badge** (or `run --no-commentary`) when you don't want commentary: off air
  makes no model or voice calls, and shots are still recorded.
- **Canned lines** (see [Canned lines](#canned-lines)): `canned.preset: cheaper` takes the busiest
  lines from a pack, and `cheapest` makes no model calls at all; with `canned.voice: pack`, those
  lines cost nothing to voice either.
- **Voice on the PC**: Kokoro voices cost nothing per line, which removes most of the bill
  (see [Choosing a setup](#choosing-a-setup)); Ollama for the text too makes it $0.
- **See what you actually spent.** `logs/usage.jsonl` gets a row for every model call (Jev's minimap
  requests too, as provider `typesafe`, or `openrouter` with `minimap.via: openrouter`), every voice request (`kind: tts`: time to first audio, audio length, outcome, estimated cost) and every line
  aired or dropped (`kind: line`: how long it waited to start). `cost` totals them per night: text
  cost by provider, voice cost, minutes voiced vs aired, voice requests that never answered, time to
  first audio and line wait (median/90th percentile), and lines dropped. The booth log also ends each
  session with an "Audio this session" line.

```
python -m commentator cost                          # spend and voice latency per night
python -m commentator cost --as-model claude-sonnet-5-5   # the text calls repriced on a Claude model
```

## Privacy

The full list of what RoundLocker sends anywhere is in the [privacy policy](../PRIVACY.md).
With the default cloud setup, the booth sends to OpenAI and Anthropic what the commentators need
to talk: player names, shot and score data, and the league file's context (notes, storylines).
The pre-shot hazard look also sends a screenshot of GSPro to the vision model (Claude by default;
turn it off with `screen.send_images: false`). With `minimap.provider: jev`, a crop of the minimap
goes to TypeSafe's Jev instead. Every spoken line's text goes to OpenAI to be
voiced (unless the voices run on the PC with Kokoro). Nothing else leaves the PC: the shot database, transcripts and logs stay in `logs/`. The
fully local setup (Ollama and Kokoro) sends nothing at all. Optional features that reach out are
off by default: Squabbit handicaps (`squabbit.enabled`) and golf news (`news.enabled`), live scores (`scores.enabled`: ESPN's public scoreboards
for a tour leaderboard and your local teams), course trivia (`trivia.enabled`: the course's name to
Wikipedia), and the local weather (`weather.enabled`), which sends only the shed's location (looked up
once from `weather.location`) to Open-Meteo every 30 minutes. The weather is colour for
the opener, the closer and the odd between-holes line; the booth also knows the day and time.
The opener also gets the course's GSPro listing, read from the course's own files: its whole description
(for the model to paraphrase; only an outlier over 4,000 characters is cut, at a sentence end) and
style tags. They're colour for a brief touch at most: the opener is still about the format and the
players.

## ON AIR badge

While the booth runs, a small "ON AIR" badge with a pulsing red dot sits over
GSPro, in the top strip between the wind readout and the hole box. Click it to go off air: the
booth stops talking at once and makes no model or voice calls, but keeps recording every shot and
round. Click again to go back on air, mid-round included. It changes the running booth only;
`commentary.enabled` still decides how the booth starts (starting off air, the badge can still put
it on air if the API keys are set). It never takes focus from GSPro and stays on top of it, on
whichever monitor GSPro is on, and hides while GSPro is closed or minimized. Move,
resize or hide it with the `overlay` section of the config. GSPro must be windowed or borderless,
not exclusive fullscreen, for anything to draw over it.
