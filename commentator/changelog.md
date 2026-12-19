# What's new in RoundLocker

<!-- Shown in the Windows app after an update (and under "What's new" in its menu), and on the stats
page: each release's heading is the version it ships in, newest first. "Stats page" items show on the
stats page and in the app; "Booth" items only in the app. Plain words, one line each, for the players. -->

## 0.1.204

### Stats page
- A round's scorecard shows everyone in it, in the order they teed off, with the player you opened highlighted. Tap another row to see their round.
- Share card on a round with more than one player asks who goes on the card: everyone (the default) or the players you tick. The card shows each one's score and row on the card, with the highlighted player's numbers.

## 0.1.203

### Stats page
- Shotcast is now RoundLocker, with a new logo. The page's title is RoundLocker unless you've given it your own name (Settings, Sharing).

### Booth
- Shotcast is now RoundLocker: a new name and tray icon, and the Start menu shortcut is RoundLocker. Your settings, season, videos and OBS setup move over by themselves (your files now live in %LOCALAPPDATA%\RoundLocker), and updates keep coming as before.
- The `shotcast` command is gone: in the tray's Command prompt (or a script or scheduled task of your own), use `roundlocker` instead.
- Streaming with your own OBS (not the one the app set up)? Point its recording at %LOCALAPPDATA%\RoundLocker\live instead of %LOCALAPPDATA%\Shotcast\live, or the live stream stops.

## 0.1.202

### Booth
- A GSPro update no longer puts up a warning by itself: the booth only flags something GSPro's update actually broke.

## 0.1.201

### Stats page
- A new Shotcast logo: a lime golf ball sending out two waves. It's in the page's header, its browser tab, its home-screen icon and the share cards.

### Booth
- The tray icon and the app's icons have the new logo.

## 0.1.200

### Booth
- GSPro's Skill Test (the practice area and its custom rounds, like 20 wedges from 90 yards) is treated like the range: the booth stays quiet and records nothing.

## 0.1.197

### Booth
- New in the tray menu: Set up the AI booth walks you through choosing the models and voices, asks for just the keys they need (with a Check and where to get each), then tests it.
- Test the booth has each model answer and both commentators speak through your speakers, and says in plain words what to fix when something fails.
- A booth that's on but missing an API key now says which ones, all at once, and offers to set it up or turn the AI booth off (so a booth left on without keys doesn't ask again at every start).
- The tray menu is tidier: the AI booth's items sit together, and the set-once switches (updates, Start with Windows, the ready notice) are under Options.

## 0.1.196

### Stats page
- Yards or meters and mph or km/h are now set for the whole league in Shotcast's settings, instead of in a menu at the top of the stats page.
- The player menu at the top of the stats page is gone. To see just one player's rounds and records, use **Show only** on their player page, or bookmark that link; tap the × by their name at the top to see everyone again.

## 0.1.195

### Booth
- Throw your club (Shift+C in GSPro) and the booth has something to say about it: the shot that set it off, a repeat offence, or a throw before you've even hit one.

## 0.1.194

### Stats page
- Pick yards or meters and mph or km/h in the menu at the top of the stats page; your browser remembers it. Drives, carries, putts, the hole replays and course lengths, moments and highlight reels all follow it.
- Scramble and alternate shot rounds show their one-putts, two-putts and three-putts too.
- The closest-to-the-pin box keeps long names and distances inside it.

### Booth
- Alternate shot is only GSPro's own alternate shot mode with both partners set up. A team playing on one GSPro profile is no longer taken for alternate shot.

## 0.1.192

### Stats page
- A week's recap shows the standings as that week left them, even when a later week was due the same day.
- The home page's league weeks link only their own recaps, not the latest one.

## 0.1.191

### Stats page
- League recaps tell the story of the week: the shots that swung the race, picked by strokes gained, with each clip trimmed to its shot and called as it happens.
- Each team's recap ends on the shot that finished its own round, even when two teams played the same round.
- In best ball, a recap shows the ball that counted after handicap strokes, not just the lowest score.
- Recap clips play on until the ball comes to rest.

## 0.1.190

### Stats page
- When two league weeks are due on the same date, each gets its own recap.
- League recaps and standings now catch up after the computer sleeps through midnight or Shotcast restarts, instead of waiting for the next round.

## 0.1.189

### Stats page
- Highlight reels play an approach that set up a birdie or eagle together with the putt that holed it, and count a close approach from 175 yards or more as a bigger moment.

## 0.1.188

### Booth
- If you quit on the first tee or GSPro restarts, playing the same tee again now starts a fresh round and keeps your drive on the new card.

## 0.1.187

### Booth
- A player who just goes by a short first name is called by full name or that name: David Hayes or Dave, not David "Dave" Hayes.

## 0.1.186

### Stats page
- In a round summary, fairways and greens show how many as well as the percent (like 3/9), for each partner too.

## 0.1.185

### Stats page
- In alternate shot and scramble round summaries, each partner now gets their greens in regulation too, next to their fairways.

## 0.1.184

### Booth
- A new Tone setting (Settings > Booth > Tone): keep the friendly broadcast, or have the booth roast the golf. It never swears or gets personal.
- A round's first tee shot, hit before the booth has finished starting the round, now stays in the round instead of being filed as practice.

### Stats page
- Alternate shot and scramble rounds now get a round summary: the team's strokes gained, best and worst shots and holes, and a toggle to see each partner's own, against their season.
- In a scramble, a partner's missed putts the team didn't play now count in their putting strokes gained, so it no longer reads too high.
- A few past rounds whose first tee shot was filed as practice get it back.

## 0.1.183

### Booth
- With a Shotcast booth, the commentary for each shot starts a little sooner: the app keeps its connection to the booth open between shots.

### Stats page
- In alternate shot, a long putt that drops after the booth has moved on now counts as holed (and shows up in the records, like the longest putt), and a putt that stops short now counts as missed.
- The Shots tab and the per-shot "leave this shot out" button are gone: a round's shots are on its round page and hole replays, and a whole round can still be left out of the stats. Shots you left out before stay left out.

## 0.1.180

### Booth
- When GSPro's first tee misreads a league player's name (Jay as "ray"), the booth now matches it to the player from the setup screen and still makes it a league round, with the Squabbit question going up before the first hole ends.

## 0.1.179

### Stats page
- A hole GSPro picked up at the maximum score with the ball in the water (or anywhere short of the cup) no longer counts as a tap-in, so that shot can't show up as the round's best shot.

## 0.1.178

### Booth
- The booth can now tell a ball that bounced off rocks from one that hit the cart path (GSPro gives both the same surface), so a ricochet off the rocks is no longer called "the cart path".
- When a player drops out partway through a round (renamed "Empty Slot" on GSPro's Players screen), the booth now notices: it stops talking about them as if they were still playing, and the shots and scores of the players who move up into their slot go to the right people.

## 0.1.177

### Booth
- The booth can do all its writing, and the map read before a shot, through a single OpenRouter key instead of separate OpenAI, Anthropic and TypeSafe keys (the voices keep their own).

## 0.1.176

### Stats page
- In a league where everyone plays for themselves, league rounds no longer show the player's last name twice (like "Lucas Winker Winker").

## 0.1.173

### Stats page
- A team's week score now shows once they've posted every hole on Squabbit, even if nobody has opened Squabbit's leaderboard since; it showed the leaderboard's out-of-date number (like +1 thru 1) until then.

## 0.1.171

### Booth
- Commentary is back: 0.1.169's booth started recording only, with no commentary.

## 0.1.169

### Booth
- Saying no to Squabbit and then calling the round practice no longer stops the Squabbit question for your real league round: it's asked again when you start it.

## 0.1.168

### Booth
- A question the booth puts on screen (like whether to update Squabbit) now always goes away once it's answered; one could stay up for good, ignoring clicks, and stop the ON AIR badge.
- Quitting Shotcast from its tray icon now always closes it; it could stay running with the booth stopped, so starting Shotcast again did nothing.

## 0.1.167

### Stats page
- Courses on the league schedule now show by the league's name, and players by their roster name, including rounds played before the league file named them.

### Booth
- Individual stroke play leagues: any group of league players on the tee now plays a league round, each for themselves.

## 0.1.166

### Stats page
- Fairways, greens, sand saves and longest drive now follow GSPro's own record of where each shot finished, so a drive the screen read in the rough but GSPro had in the fairway counts as a fairway hit.
- A green in regulation is no longer counted when the ball rolled off the green and the next shot was played from off it.
- Past rounds' stats are rechecked against their shots once after this update, correcting any that were off.

## 0.1.165

### Booth
- A ball into the trees is now called at the height GSPro actually flew it, so a bush, low branches and high up in a tree are told apart far more reliably off the tee.
- The mid-flight call now reads how far left or right the ball will finish from the shot itself, as GSPro flies it, whether or not the launch monitor sends offline.
- The mid-flight call is now timed to the ball's flight: it can start any time up to just before the ball comes down, and is skipped rather than said after it lands.
- Courses are recognised more reliably, including tournaments and courses with the same name.

## 0.1.164

### Booth
- The mid-flight call now judges a course's altitude shot by shot, as GSPro flies the ball: a high iron gains more up high than a low-spin drive, and a low punch can even come up shorter.
- Shots off dirt, leaves, pine straw and semi rough now come up short in the mid-flight call as they do in GSPro, and a low launch out of the rough loses more.
- A launch monitor that sends GSPro no carry now gets a mid-flight call on big hooks, slices and thin shots too, with GSPro's carry worked out to within about a yard.

## 0.1.163

### Stats page
- A chip-in in a scramble or alternate shot round is now one of the season's moments, for the player who holed it.
- A chip-in tops the closest chips as holed, rather than counting as far from the hole as it was struck.

## 0.1.162

### Booth
- Updating Squabbit as you play no longer stops when a hole the booth posted shows up blank on Squabbit (as a phone with the card open can leave it); the booth puts the score back and carries on.

## 0.1.161

### Booth
- Behind-the-scenes groundwork only: nothing changes in how the booth or the stats page works.

## 0.1.160

### Stats page
- After the booth posts a finished round to Squabbit, the league cards pick up Squabbit's total within about a minute, so the team's * no longer stays until the next round starts.

## 0.1.159

### Stats page
- A team listed twice on a week's leaderboard (a setup mistake) now counts once, on its best posted score, so it can't earn points twice or push other teams down.

## 0.1.157

### Stats page
- When GSPro picks up a hole at the maximum score, the last shot no longer shows as a hole-out; it shows how far the ball was left. Past rounds are corrected too.

### Booth
- The booth no longer calls a shot that ended in a pick-up a hole-out.

## 0.1.156

### Booth
- Problem reports leave out your Windows account name wherever it shows up in a file path.
- The booth keeps a light log of how much CPU, memory and graphics card it, GSPro and OBS use during a round, so problem reports can show whether it's slowing the game down.

## 0.1.155

### Booth
- The end-of-round sign-off knows how the score moved hole by hole, so it won't claim a player stayed under par all day when they didn't.

## 0.1.154

### Booth
- After a pick-up, the booth takes the hole's score straight from GSPro instead of reading the scorecard off the screen.

## 0.1.153

### Booth
- More variety when a shot hits a tree or bush in the air: 30 calls to pick from in each language, up from 6.

## 0.1.152

### Stats page
- Long drives that keep rolling get their full distance: the booth now waits for GSPro's own record of where the ball stopped instead of giving up after a few seconds.
- Wentworth by the Sea (played from GSPro's Balsams folder) gets the same GSPro round records as every other course.
- A hole conceded on the tee counts as a picked-up hole at your concede setting, not as penalty strokes.

### Booth
- The booth takes where the ball stopped from GSPro's own record of the shot instead of watching the screen for it.
- At a course played 3,000 feet up or higher, the booth can mention the thin air on drives.

## 0.1.151

### Stats page
- Scores, lies and who hit each shot now come from GSPro's own round records instead of reading the screen, so they're right more often, including in scrambles.
- Fixed shots on one hole sometimes being filed under the next hole.
- Scramble rounds no longer count the teammates' copies of a holing putt as extra strokes.
- Club numbers a player's launch monitor doesn't measure for that club (it reports them as 0) are left out instead of dragging down their averages.

### Booth
- The opener and trivia can draw on GSPro's own notes about the course.
- The booth picks up GSPro's wrong-hole score correction.
- New reactions for a ball that finishes on bare dirt, in fallen leaves or on rocks.
- News, trivia and live-score asides get their own model setting.
- Hole wrap-ups are checked against how the hole actually finished.
- Problem reports can include a short description of what went wrong.

## 0.1.150

### Stats page
- A player who joined late or left partway now counts as a part-played round, not a finished one, so their score isn't compared with full rounds.
- Shots the booth caught without a name (no round started in it) are named from GSPro's own record of the round: who hit them, which hole, and which stroke.

### Booth
- Players added or removed in GSPro partway through a round are followed: someone who leaves keeps the holes they played and nothing waits on them, and someone who joins gets only their own holes. GSPro opening its player menu mid-round is the cue to check, so a removal is picked up after the next hole, a player swapped in for another takes their place, and a newcomer whose name is close to a player's isn't mistaken for them.
- A phone alert when another program has covered GSPro for over 3 minutes, which leaves the booth unable to read the screen.

## 0.1.149

### Booth
- Fixed the booth going blind after names were typed with the Windows touch keyboard: it no longer mistakes the keyboard's invisible handwriting layer for a window covering GSPro (0.1.148's fix missed it).

## 0.1.148

### Booth
- Fixed the booth going blind after names were typed with the Windows touch keyboard: it no longer mistakes the keyboard's invisible handwriting layer for a window covering GSPro.

## 0.1.147

### Booth
- The round's opener, wrap-up, news asides and chat takes are written by a newer, quicker model that sticks to the facts better.
- Players and guests can go by a nickname on air: introduced as First "Nickname" Last, then called by the nickname.
- Fixed GSPro being misread when it draws black bars around its picture, which could turn a league round into practice.

## 0.1.146

### Booth
- Turned Squabbit down? The booth now asks whether it's a league round, and "No, practice" keeps it out of the league.

### Stats page
- Phone alerts: turning alerts on or changing them no longer leaves extra copies of your phone signed up.

## 0.1.145

### Stats page
- A scramble round's "Shots used" now adds up to the score when a hole was picked up: the last stroke counts for whoever hit it.

## 0.1.144

### Booth
- The commentators no longer hand their own predictions to each other ("You called for simple" from the one who called it).
- A solo round no longer says a player has never played a course they've played as part of a team.

## 0.1.143

### Stats page
- Courses under the League filter now include the league's scramble and alternate-shot cards, one per team; practice stays individual rounds only.

### Booth
- League openers lead with the league race: the week's scores to beat, the standings, a rival team.
- How the league has scored a hole now comes up on the holes that stand out (playing tough, the hardest or easiest of the round, or nobody has birdied it), up to three holes a round.

## 0.1.142

### Stats page
- The hole replay shows a scramble's out-of-bounds tee shots, where they landed, marked out of bounds.
- A round's opening call now shows with the round even when the booth had sat idle before it.

### Booth
- Scramble closest to the pin: once both balls are in, the booth asks about entering the team's closer ball on the green, with its distance in feet and inches.
- In a scramble, a player no longer gets credited with his partner's distance to the pin.
- Fewer wrong running scores, no "longest drive in the league" when a longer one came earlier that day, and penalty calls no longer say "unmentioned".

## 0.1.141

### Booth
- Super-ultrawide (32:9) screens now read the hole's par and length and the club box, and the booth spots a lefty's flipped HUD on screens wider than 16:9.
- The screen check now recognises GSPro's setup tabs on 32:9 screens.

## 0.1.140

### Booth
- The booth only warns about a GSPro screen size it hasn't played a round at, so turning a projector on and off, or a windowed GSPro, no longer raises the warning again and again.

## 0.1.139

### Booth
- Launch monitors that don't send a carry (like springbok's MLM2PRO-GSPro-Connector) now get the in-flight call on normal full swings, from a carry worked out from the ball numbers. Tops, thin shots and big hooks or slices are left without one.

## 0.1.138

### Booth
- Club speed, path, face and attack angle for more launch monitors, read from their own software as you play: FlightScope (Mevo, Mevo+, X3), rela and OpenSkyPlus (SkyTrak), and springbok's MLM2PRO-GSPro-Connector (MLM2PRO, Garmin R10 and the monitors it reads off the screen).
- On GSPro 3.59, full swings from FlightScope and rela are called while the ball is still in the air, like Uneekor's.
- Problem reports include the launch monitor's own files, with sign-ins and keys blanked out, so we can learn monitors we haven't seen yet.

## 0.1.137

### Stats page
- A player's page lists their rounds 20 at a time, with a button for more.

## 0.1.136

### Stats page
- The stats page opens faster: a round's scorecard and details load when you open the round, so the page stays light however many rounds you've played.
- The Rounds list shows 50 rounds at a time, with a button for more.

## 0.1.135

### Stats page
- The stats page builds much faster and stays quick as the seasons pile up, even after years of play.
- Gapping is worked out from each player's swings over the last 12 months, so it shows the bag as it is now.
- A round and its shots can be excluded, deleted or edited from three minutes after the round ends, not while it's being played. Practice shots can still be edited straight away.

### Booth
- The booth starts right away, even after an update: the stats page builds in the background.
- Before an update changes the season file, Shotcast keeps a copy of it, so you can go back to the earlier version with your stats as they were. If the copy can't be made, the booth doesn't start and says why.
- The booth avoids repeating itself based on the last year of commentary, which keeps its start quick after years of play.

## 0.1.134

### Stats page
- The side view of a shot draws the ground sloping from where it was hit to where it landed, so downhill and uphill shots read clearly, and says how far below or above the tee it came down.

## 0.1.133

### Stats page
- Tap a shot in a hole replay to watch it from the side and overhead: the ball's height all the way out, its apex, carry, total, hang time and how steeply it came down, with the landing in slow motion up close (GSPro 3.59 and later).

## 0.1.132

### Stats page
- Each player's page has a dispersion chart: where each club's full swings finish, with a ring around 95% of them, and the gapping table shows each club's typical miss and how wide it sprays.

## 0.1.131

### Stats page
- Hole replays draw each shot the way GSPro tracked it, its real flight and roll, with a ○ where it landed (GSPro 3.59 and later).
- Carry, total, lies and where each shot finished come straight from GSPro's own record of the round, so they're exact, and tee shots and drops start from the right spot.

## 0.1.130

### Booth
- In practice rounds the booth knows who's leading and by how much, so it no longer calls the leader "one behind" or invents a lead.
- A call the booth makes ("I'm calling it in") is judged only by the shot it was about, never held to a later one or claimed as coming true when it didn't.
- Every putt is called for what it's actually for: a par putt is no longer a "birdie putt".

## 0.1.129

### Booth
- Turning the booth off only quiets the commentary: the live stream keeps going (with the game's sound), so the round still gets its replay and highlight reel.
- A league-night round set up for all 18 holes now gets the Squabbit question on the tee of the week's first hole, and posts only the week's holes.

## 0.1.128

### Booth
- Much lighter on the PC between rounds: on the driving range the booth no longer looks for the setup screen and checks the screen a third as often, and its text reading no longer keeps CPU cores busy while idle, so GSPro stays smooth.

## 0.1.126

### Booth
- Ultrawide screens (21:9 and wider) are read in full: the top data tile, the setup screen's tabs, Play button and player names (five cards to a row) all line up.

## 0.1.125

### Booth
- The booth can use a second voice service (Microsoft Azure) once Google's free monthly allowance runs low, picking the voices at the start of each round so they never change mid-round.

## 0.1.124

### Booth
- GSPro in a window (any size) is read as well as full screen: its title bar no longer stops the booth seeing who's up or starting the round.
- A round whose start the booth missed is picked up once a scorecard shows it.

## 0.1.123

### Stats page
- Club gapping uses only shots from the tee and fairway: from the rough GSPro often records a shorter club than the one swung. A club with too few of those is starred.

## 0.1.122

### Booth
- Chipping off the green with a wedge gets its own (fun) call instead of being called a putt, and a mention in the sign-off.
- Calls written before the swing no longer guess the club ("the iron holds its line" over a driver).
- Quitting on a new hole's tee no longer introduces that hole before the sign-off.
- The sign-off no longer opens with "Good afternoon".

## 0.1.121

### Stats page
- Scramble tee shots saved as finishing on the tee get their real lie (fairway, rough, sand) in past rounds.

### Booth
- A shot is never saved as coming to rest on the tee.
- After a hole, the booth gives the right overall score, not just the hole's ("two under overall" after an eagle at three under).
- In a scramble, the booth no longer says which ball the team picked before everyone has hit, or sets up a player's next shot before their partner has played.

## 0.1.120

### Booth
- Shots are followed to where they stop again, instead of being called from mid-flight ("found the fairway", "missed the green") when the camera passed over sky or sand.

## 0.1.119

### Stats page
- Mid-hole shots that were saved as a tee shot (and the penalty strokes that came with them) are corrected in past rounds, and are no longer misread.
- A scramble's hole replay shows the team's stroke into a penalty area.

### Booth
- When a player re-tees right after a partner's swing, the call is about the right player.
- Scramble scores are spoken as the team's, and one partner's wet ball isn't called the team's penalty.
- A replayed putt or shot is called from the right distance.

## 0.1.118

### Booth
- Saving a change to the stats page's settings (its name, colours, season start or where it goes) republishes the stats page about a minute later, with a notice, instead of waiting for the next round.

## 0.1.117

### Booth
- The stats page's colours can be set in Settings, under Sharing, to match your league's own site; they stay through every publish and update.

## 0.1.116

### Stats page
- Highlight reels play each shot until the ball stops and end soon after, instead of cutting off a chip or approach that finishes inside gimme range.

## 0.1.115

### Booth
- A second round of the day is only called a season best if it beats the first one too.

## 0.1.114

### Stats page
- Tapping an eagle or ace alert plays the hole on video, and a new league record alert plays the shot.

### Booth
- A long practice drive is no longer called "the league's longest": only league rounds set league records.

## 0.1.113

### Stats page
- A "Previous shot" button under round videos and highlight reels goes back to the start of the swing, or the one before.

### Booth
- The hole-result banner ("Par", "Birdie") is no longer mistaken for another player on 4K screens.

## 0.1.112

### Booth
- Faster read of the other players' scores on 4K screens: about twice as quick, and it catches a few scores it used to miss.

## 0.1.111

### Stats page
- Videos start right before the swing: Watch buttons, highlight reels and record clips no longer show several seconds of the ball sitting there first.
- Double-tap the right side of a video to skip ahead 5 seconds, the left to go back (tap again for more).
- A "Next shot" button on round videos and highlight reels jumps straight to the next swing.

## 0.1.110

### Stats page
- Alternate shot approach distances are right: a shot was being kept as finishing at gimme range (or in the hole) instead of where the partner played the next one from, so highlights said "stuffs it to 4 ft" for a 23-footer. Past rounds are fixed too.

## 0.1.109

### Stats page
- Back works after switching tabs: going from Home to the schedule (or any tab, or a course's details) and pressing Back returns to where you were.

## 0.1.108

### Booth
- Faster read of each shot's setup: the slope readout no longer takes most of the time, so the booth has the lie and the player sooner.

## 0.1.107

### Booth
- More varied calls while the ball's in the air: the booth sees its last few and stops reaching for the same words ("peeling", "bending… in play").
- A shot that can't reach the green (a drive, a long second, a layup) is called at the fairway or the layup, not the flag; reach is judged from the player's own usual drive.
- Truer left and right calls in flight: the projection is now tuned to where a thousand of the season's shots actually finished, and it follows your aim, so aiming right of the flag to draw it back is called at the flag, not as a pull left.
- Laying up or chipping out sideways from trouble: when you click a spot well short of the flag, or a tree blocks the line, the booth calls the shot at that spot, not "at the flag".
- Draws and fades are called against the flag: a ball aimed right that's drawing back is called coming back to the pin, not as a hook, and "short" or "long" counts the roll, with no yardages guessed mid-flight.
- Layups, chip-outs and draws or fades working back to the flag now get their own line written before the swing, so they're called the instant the ball's struck instead of a beat later.
- A long shot from the fairway or rough is called (and recorded) as a 3-wood, not a driver: newer GSPro shows the driver for any long shot, but a driver only comes out on the tee. Those already in your stats are corrected too.
- Chips and pitches are called on how they finished, not on their start line, curve or strike numbers.
- Reach counts the lie: from deep rough or sand the booth knows the green may be out of reach, and afterwards it can tell a good recovery from a shot that should have found the green.

## 0.1.106

### Stats page
- Tapping ▶ Highlights now plays the round's highlight reel; before, it did nothing.

## 0.1.105

### Booth
- The booth only reads GSPro: anything in front of it (a browser, Discord, a chat window) or beside a windowed GSPro is blacked out before it's read, so it never ends up in the booth's log or a problem report.

## 0.1.103

### Stats page
- Alternate-shot hole replays draw each stroke's line to where the partner played the next one.

### Booth
- The booth's own badge, health list and popups are kept out of its screen reads (its warning was being read as the course name). They also no longer show in a stream that captures the screen.
- In a scramble, the ball the team played on keeps the lie from GSPro's log; the pick screen's read is used for the other balls.

## 0.1.102

### Booth
- Swapping players' order on GSPro's setup screen no longer mixes up whose shot was whose (a holed putt was being given to the partner's stroke before it).
- A scramble or alternate shot with more than two players takes its teams from the team colours on GSPro's PLAYERS tab.

## 0.1.101

### Booth
- When the booth isn't sure of a closest-to-the-pin tee shot (say a gimme that might be on the fringe), a box on the sim asks before it goes on Squabbit. Fix the distance if it's off and post it, or leave it to enter yourself.
- GSPro's alternate shot mode is called as one team ball with one score, not two players' scores.
- Wentworth by the Sea gets its own card (pars and yardages) even when it's installed under another course's name.

## 0.1.100

### Stats page
- The league home shows the weeks due on the same date together, with arrows to look back at past dates.

### Booth
- On a league round, a box on the sim asks whether to update Squabbit as you play. Say yes and each hole's score goes on your team's week card as you finish it, along with closest-to-the-pin tee shots. Nothing goes over anything already on your card.

## 0.1.99

### Stats page
- Closest-to-the-pin distances show in feet, however far.

### Booth
- The booth reads the scramble pick screen on older GSPro versions too (USE buttons), and reads each ball's lie more reliably.
- Closest-to-the-pin distances are called in feet, however far.

## 0.1.98

### Booth
- Commentary lines that run a few words long now air whole instead of being cut short or skipped.
- On the driving range, the booth really does stop re-reading the setup screen (the sky behind it looked like a lit tab).

## 0.1.97

### Stats page
- League rounds show their **net score** (after handicap strokes) on the Rounds tab and the round's page.

### Booth
- Between rounds on the range, the booth no longer re-reads the setup screen several times a second.

## 0.1.96

### Stats page
- The league card shows each week's **closest to the pin** on every par 3 played on the sim.
- Scramble rounds record every ball's distance to the pin and lie, including the balls the team didn't pick.
- A conceded putt's distance is the ball's real distance to the hole, not the gimme circle.

### Booth
- The ball's resting lie is named far more often: the booth watches the ball stop much more closely.
- A ball pausing on a crest before rolling on is read again where it finally stops.
- A scramble's ball pick is no longer counted as a mulligan.
- Alternate shot rounds use GSPro's own scores.
- A league round started with the wrong number of holes and quit after the right ones counts for the week.

## 0.1.95

### Booth
- A locked PC or a sleeping display no longer fills the log with hundreds of errors a minute.

## 0.1.94

### Stats page
- A **hole replay** shows the card's score, marked "(max)", when GSPro capped the hole at its maximum.
- Hole replays use the exact pin GSPro 4.0 logs for the hole when it has one.

### Booth
- Reading the screen is several times faster, so calls come quicker after a shot.
- A ball into a **bush** is called a bush when GSPro says it was one, not a tree.
- GSPro 4.0's **Semi**, **Pine** and **Timber** lies are read from the screen.
- The scorecard check is lighter between holes in GSPro 4.0.
- The resting lie is right when the next player is up the moment the ball stops.
- Minimaps sent to Jev are big enough for it again.

## 0.1.93

### Stats page
- The home page's handicap shows when it's from **no-mulligan rounds** only.

## 0.1.92

### Booth
- **Phone alerts** work without the live chat: the site's table is under Settings → Sharing → **Site table (chat and alerts)**, next to the **Phone alerts** switch.

## 0.1.91

### Stats page
- **Alerts** works in Firefox too.
- "We're live" alerts can be for any round or for league and tournament rounds only.
- Alerts only offers what your booth sends: no league alerts without a league, no "We're live" without the live stream.
- The site password is optional.

### Booth
- The booth knows when a chatter is a league player, or one of the players out there typing between shots.
- The booth doesn't make up predictions it never made.

## 0.1.90

### Booth
- A **re-tee after water** in GSPro 4.0 counts the penalty stroke (GSPro leaves it out), and the drive isn't counted as a fairway hit.
- GSPro 4.0's splash is read from its log again, so water is called the moment the ball goes in.

## 0.1.88

### Booth
- Works with **GSPro 4.0**: the Settings folder check and Find GSPro know its new folder.
- **Out of bounds** gets called on the shot itself in GSPro 4.0, not only before the next one.
- The lie comes from the player box in GSPro 4.0 and the beta ("Deep" is deep rough), with the minimap as backup.
- A round quit part-way through keeps its last finished hole.
- A drive hit right after **Tee Off** from a course's range is called on the right hole.
- Each round stores GSPro's green and fairway firmness (4.0) and the launch monitor.

## 0.1.87

### Stats page
- **Phone alerts:** tap **🔔 Alerts** at the top of the stats page and pick what you'd like a
  notification for: the booth going live, a league round posted, a league record falling, an eagle or
  an ace, or the week's recap. On an iPhone, tap **📲 Get the app** first to add the page to your
  home screen.
- **What's new:** a card like this one on the stats page when something new arrives.

### Booth
- A **What's new** window after each update, and in the tray menu any time.
- **Phone alerts** are on whenever the live chat is (Settings → Chat → Phone alerts).

## 0.1.86

### Booth
- A player who only appeared during setup no longer shows up in the round.
- Updates can install with GSPro still open, once nobody has played for a while.

## 0.1.85

### Booth
- A downloaded update installs itself as Shotcast starts, or once GSPro has been closed for 30 minutes
  (tray menu: Install updates automatically).

## 0.1.84

### Stats page
- **League recap:** each league week gets a recap video, told like a tournament broadcast, with the
  results card, a net leaderboard and the shots that changed the lead (Watch → Round replays).
- **Highlight reels:** every round gets a reel of its best moments, a few minutes long (▶ Highlights on
  the round).

## 0.1.83

### Stats page
- **League board:** the Home tab shows the league week's board and the season standings, kept up to
  date from Squabbit.
- The Live tab shows the week's board under the video during a league round.

## 0.1.82

### Stats page
- The live chat knows which hole and shot you were watching, and the booth catches you up if your
  stream fell behind.
- Chat can't be sent from well behind live: jump to live first.

### Booth
- The tray asks before Quit, so the stream doesn't go off air by mistake.

## 0.1.81

### Stats page
- The booth reads the live chat when a shot leaves it a gap to talk about it.

### Booth
- Fewer wrong calls: no false mulligan after a hole-out, and holed putts name the right score.
- The tray shows the booth starting until it's ready, with a tick box for the "booth is ready" notice.

## 0.1.80

### Stats page
- Each round gets its own live chat.
- A round's buttons are grouped into Watch and Share.

### Booth
- **Practice mode:** the booth stays quiet and saves nothing while you practise.
- Exclude or delete a round from the Rounds tab on the PC's own stats page.
