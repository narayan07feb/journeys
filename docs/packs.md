# Pack format

A pack is a folder. The core loads it by path (`--pack` or `JOURNEYS_PACK`). Keep a company's pack
in its own private repo; this repo has only `examples/settings-pack` (Android's Settings app).

```
my-pack/
  pack.yaml
  map/screens.yaml
  map/edges.yaml
  journeys/*.yaml
  drafts/*.yaml   new journeys: run only with `run NAME --draft`, never in sets or `all`
  sets.yaml
  hooks/          scripts the pack names
  fake/app.yaml   optional: a model of the app for `--driver fake`
```

The exact format, every step and action, and a worked example are in
[skills/journeys/references/format.md](../skills/journeys/references/format.md).

## pack.yaml

```yaml
name: my-app                 # also the state folder's name
app: com.example.app
driver: maestro              # the team's answer: maestro, speedrun or appium (fake for tests); never guessed,
                             # a pack without it makes every device command ask the user
env: [SEARCH_TEXT]           # variables a journey may use as ${SEARCH_TEXT}
accounts:                    # test accounts: values only from env vars, never in the pack
  main: {user: APP_USER, password: APP_PASSWORD}     # ${APP_USER} or ${main.user}
hooks:
  set_flag: [hooks/set_flag.sh]     # argv; the step's args come as one JSON text at the end
  reset_flag: [hooks/reset_flag.sh]  # cleanup, for after:
  new_user: [python3, hooks/new_user.py]
  delete_user: [python3, hooks/delete_user.py]
events:
  check: [hooks/check_event.sh]     # prints {"fired": true} when the event was seen
build:   [[./gradlew, assembleDebug]]
install: [[adb, -s, "{serial}", install, -r, app/build/outputs/apk/debug/app-debug.apk]]
not_covered:                 # features no journey covers, one line each: `journeys results` counts them in all features
  - "Ads: a real ad needs the network"
devices:
  allow_settings_changes: emulator  # devices Journeys may change: emulator, any, or a list of serials.
                                    # --dka sets "don't keep activities" over adb (maestro, speedrun, appium).
                                    # appium starts only where changes are allowed (it installs its helpers).
                                    # On a device not listed --dka is refused (the fake driver models an
                                    # emulator), and Speedrun does not start when it would change the phone
                                    # (Android 13+, other agent builds, a Maestro driver, animation scales)
  animations: normal                # speedrun driver only: --animations normal leaves the scales at 1
tap_all:
  allowed: true                     # false: tap-all and explore-on-failure never tap in this app
  deny: [{text: "/(?i)delete account/"}, {id: logout_button}]   # never tapped (rules as for screens);
                                    # a text rule also reads the id's name (delete_account, btnDelete);
                                    # an element with the same text or id as a denied one is skipped too;
                                    # speedrun driver: not for an id two views share (README, below the driver table);
                                    # rule values are quoted text, and a broken
                                    # rule stops tap-all until validate passes
```

Tap-all and explore always skip a built-in deny list (reset, erase, uninstall, Wi-Fi, airplane mode,
Bluetooth, sign out, pay, buy, send, share, ...); `deny` adds to it. On a screen that shows a denied word
("Delete all your data?"), they also skip its confirm buttons (Yes, OK, Confirm, Continue, Accept,
Agree, Allow, Proceed, Apply, Enable, Turn on, Update, Got it). The same holds on a screen with warning words and
no denied word ("Are you sure?", "cannot be undone", "permanently"). When a tap puts denied words over the same
screen (a dialog), the screen's old option list is dropped: tap-all reloads the screen, explore
stops. A tap-all that tapped nothing fails (nothing tested is not a pass). What `--max-screens` and `--max-taps` leave
out is listed in the report ("not visited", "N more beyond --max-taps"). An unmapped screen whose
buttons change on every launch (feed items as buttons) cannot be found again and counts as
unreachable: map it. After each tap, when another app
or a system screen is in front, they never tap inside it: explore goes back, tap-all restarts the app
and replays the route to the screen it was on.

Hooks and the event checker run in the pack folder with `JOURNEYS_APP`, `JOURNEYS_SERIAL` and
`JOURNEYS_PACK` in their environment. Exit 0 means it worked.

Hooks are how a journey sets up the team's server (a flag, a test user, data). Besides `hook:`
steps, a journey's `after:` and a set's `before:` / `after:` name hooks (a name or
`{name, args}`) for setup and cleanup:

- A journey's `after:` runs when the journey ends, passed or failed, and after Ctrl-C or a lost
  device. Every one runs, even when one fails (a second Ctrl-C during cleanup ends it). A failed one fails a journey that had passed (a
  flag left on must not look green); on a journey that already failed, its error is added to the
  message.
- A set's `before:` runs once before its journeys, and its `after:` once at the end, always. They
  run only when that set is the run target (`run nightly`). A failed `before:` runs no journey; the
  set's `after:` still runs. A failed set hook fails the run (exit 1),
  shows in its `error`, and is a failure in the work queue (`set <set> <phase> <hook>`, plus
  `#<hash>` of its args) until a later run of the set passes the same call. When the set is renamed
  or the call removed from sets.yaml, its failure leaves the queue (while sets.yaml has an error,
  every failure stays). Write secrets in args as `${NAME}`: the key hashes the args as written.
- Exports (`export maestro`, `export appium`) leave a journey's hook steps and `after:` out, with a
  note. A set's `before:`/`after:` are never part of an export (it writes one journey).
- New validate errors with these keys (a pack that had them ran without them before): `before:` on a
  journey; a `before:`/`after:` that is not a list; a hook map with keys other than `name` and
  `args` (so `arg:` is not dropped in silence); true, false or null keys anywhere in a hook's
  `args` (YAML reads a bare `on`, `off`, `yes` or `no` that way). A hook or `events.check` script that
  something uses must be there and executable when it is a path in the pack (`hooks/x.sh`) or a
  bare name that is a file there (`run.sh`). `~` and `$NAME` are not expanded: declare the path in
  `env:` and read it in the script. A declared script nothing uses is not checked; one only a
  draft uses stops only that draft. Only the first item is checked: with an interpreter first
  (`[python3, hooks/x.py]`) the script itself is not, and a script run directly needs a `#!` line.
- Declare the env var that holds a hook's key in `env:`: only declared values are hidden in logs
  and results. `init --server-hook NAME` adds a hook entry and a stub script that fails until it
  is written. The agent skill (`skills/journeys/references/backend-setup.md`) writes and tests
  these scripts with the team.

## Screens

```yaml
screens:
  CHECKOUT:
    title: Checkout
    match:
      all:  [{text: "Checkout"}]                 # every rule must match an element
      any:  [{id: pay_button}, {text: "Pay"}]    # at least one, when given (speedrun: not a shared id)
      none: [{text: "Your cart is empty"}]       # none may match
```

A rule has `text` (exact, or `/regex/`), `id` and `kind` (Text, Button, Field, Switch, ...).
When several screens match, the one with the most matching rules wins; a tie is "unknown".
Some drivers join a row's texts into one label or cut long texts: match those with a `/regex/`.

## Edges

```yaml
edges:
  - from: CART
    to: CHECKOUT
    do: [{tap: "Checkout"}]          # actions: the neutral words below
```

Actions (the same words in edges and in `do:` steps, for every driver):

| Action | Does |
|---|---|
| `{tap: SEL}` | Tap the element. |
| `{type: "text"}` | Type into the focused field. |
| `{erase: 10}` | Delete characters in the focused field. |
| `{press: enter}` | Press a key: enter, back, home, tab, delete, search. |
| `{scroll_to: SEL}` | Scroll down until the element shows; `{scroll_to: {element: SEL, direction: up}}`. |
| `scroll` | Scroll down once. |
| `{see: SEL}`, `{not_see: SEL}` | Check the element is (not) on screen. |
| `back`, `hide_keyboard`, `wait_idle` | |
| `launch`, `{launch: {clear_state: true}}`, `stop` | Start or stop the pack's app. |

A selector (SEL) is `"Exact text"`, `"/regex/"` (must match the whole text), `{id: name}`, or
`{text: ..., id: ..., index: 1}` (index 0 is the first match). Words from a test framework
(`tapOn`, `inputText`, ...) are a pack error that names the word to use.

An id matches by its name: `{id: login}` matches `login`, `com.example:id/login` and
`home/login`. With a package, `{id: com.example:id/login}` also needs the package to agree when the
screen shows one, so it skips `com.other:id/login` (on Maestro it needs the whole resource-id, so it also
skips a view that shows only `login`). The drivers show each element's whole resource-id
in `look` (Speedrun: as `speedrun look` prints it, so not an id two views share: README, below the
driver table), and map rules check a package the same way.
Selectors Journeys writes (proposals, `tap-all`) use the name, so they stay right in a build whose
package differs; use the index when two packages share a name (an index counts matches in the order the
driver lists them; a driver that lists them in another order picks another view). They use no id when Maestro would read
it as other views too (a name with a `/`, or another id that ends in `/name`): the text, then. An id
whose name is empty or ends in `/` (`group/`, `pkg:id/group/`) is no id, and it matches nothing.
A name that holds a `/` (`pkg:id/inbox/open`) matches only that whole name, on every driver but
Maestro: `{id: open}` no longer picks it on Appium; write the whole id, `{id: pkg:id/inbox/open}`
(`{id: inbox/open}` reads as `open`, so it can pick `pkg:id/open`). Maestro still matches
`{id: open}` on it (it reads the part after the last `/`), and refuses `{id: pkg:id/inbox/open}`.

`goto` takes the shortest path of edges.

## Journeys

A file holds one journey or a list of them.

```yaml
name: buy-one
tags: [smoke]
start: clean                  # auto (default), restart or clean: see "How a journey starts"
after: [{name: delete_user, args: {country: test}}]   # cleanup: runs passed or failed
steps:
  - hook: {name: new_user, args: {country: test}}
  - expect: HOME                  # this screen must show
  - goto: CHECKOUT                # walk the map
  - see: "Total"                  # text shown (not_see: text not shown)
  - input: "${APP_USER}"          # type
  - do: [{tap: "Pay"}]            # actions (table above)
  - event: {name: purchase}       # the pack's checker says it fired
```

### How a journey starts

- `start: auto` (the default) looks first. When the app is in front on a screen of the map, and the map has a path to the
  journey's first step (an `expect` or `goto`), it walks there. Otherwise, or when that walk breaks, it restarts the app
  once, with its data kept, and walks from there. Still lost, the journey fails and names the screen. The first `expect`
  is then a place to go to: to check which screen a launch opens, use `restart` and run with `--no-heal`.
- It also restarts when the first step is neither `expect` nor `goto`, and after any hook in the same run (the app may
  read at its start what the hook changed). It cannot see a change made before the run: use `restart` when that matters,
  or when the journey needs a fresh screen (scroll position, half-filled fields).
- `start: restart` always restarts the app and keeps its data. `start: clean` clears its data too.
- `start: {launch: false}` leaves the app as it is. The older maps still work: `{launch: true}` is `restart`,
  `{clear_state: true}` is `clean`.
- The walk to the first screen never uses an edge that starts, stops or clears the app, and never acts in another app:
  the one in front must be `app` or in `app_packages`. The same holds when healing walks on from an `expect`. A permission
  dialog is another app: list its package in `app_packages` when the map has its screen.

Each result says how it started: `current`, `restart`, `clean`, or `none` (Journeys did not start the app). Journeys
itself never installs or uninstalls the app during a run; a pack's hook may. `journeys install` skips a plain `adb -s {serial} install [-r -t -d -g] X.apk` step when the device already has
that very file (same SHA-256). It runs every other step, and installs when it cannot tell (split APKs, `--user`, a Gradle task).

Each result also has the app's `build`, read at the journey's start: `version_name`, `version_code` and the `sha256` of the
installed APK. A part that cannot be read is null (the sha of an app in split APKs always is); it never fails a journey.

`journeys results` lists every journey of the pack with its last finished result, the build and the date; the apksim simulator's last result has its own SIMULATOR column and is never the journey's last result. Its last line
is what is proven: the journeys that passed on a device on the newest build, of all features (the journeys plus the
`not_covered` list). Only maestro, speedrun or appium runs count, never the fake driver or apksim, and only on the build with the
newest result, told by its SHA-256 (64 hex digits): while the newest result is on a build with no sha (an app in split
APKs) nothing counts. A pass counts only when it is later than every result on any other build: once a newer build has a
result, the older passes stop counting, also when the old build runs again on a second phone. A result with no time makes
its journey not count, and on another build it makes nothing count. One journey counts as one feature, and a journey edited after its pass still counts. Without a
`not_covered` key, or with a broken one (a validate error), the share of all features is not told. `journeys results
--junit FILE` writes the newest run (not a tap-all) for CI: `failed` is a failure, `unverified` or never finished an error.

### A team's Maestro flow as it is

```yaml
name: checkout-flow
steps:
  - flow: ../app/.maestro/checkout.yaml     # the path starts at the pack folder
  # or: - flow: {path: ../app/.maestro/checkout.yaml, timeout_s: 900, env: {USER: "${SHOP_USER}"}}
  # or: - flow: {path: ../app/.maestro/drag.yaml, fill: {FROM: "120, 640", TO: "380, 640", COUNT: "3"}}
```

`flow` runs the file with `maestro test` where it is, so its runFlow files, scripts and launch arguments work. It
needs `driver: maestro`. Put a secret in the pack's `env:` and pass it as `${NAME}`: only those are masked everywhere.
`env` values reach Maestro with `-e` (they show in this computer's process list while
the flow runs). `timeout_s` is 600 when not given. A journey with only flow steps does not launch the app first
(`start: restart` or `start: clean` does). Journeys does not heal inside a flow, and cannot export or sync such a journey.
To set up the phone before a flow, for example a new install of the app, start the journey with a hook and give it
`start: {launch: false}`, so Journeys starts nothing and the flow starts the app:

```yaml
name: saved-games-survive
start: {launch: false}
steps:
  - hook: new_install     # the pack's script: it gets JOURNEYS_SERIAL and JOURNEYS_APP, and has 300 s
  - flow: ../app/.maestro/saves.yaml
```

The journey's `build` is read before its steps, so it names the build that was there before the hook.

Maestro reads some values while it parses the file, before `-e` values are known: a swipe's `start` and `end` in
pixels, and a launch argument (from `-e` it is always text, never a number). For those, use `fill`: each line of
the file whose whole value is `${NAME}` (`start: ${FROM}`, `count: ${COUNT}`) gets the value, in a hidden copy
next to the file (`.<name>.journeys-*.yaml`, removed after the run), and Maestro runs the copy. The key is a plain
name. A `${NAME}` anywhere else (in quotes, in a script, `\${NAME}`) stays as written; a `key: ${NAME}` line inside
quoted or block text is refused. A fill value is a quoted whole number or point `x,y` in pixels, written in the journey (not `${...}`).
It is written to disk: put no secret in fill. Only the file itself is filled, not the files it runs with `runFlow`. The copy needs a folder Journeys can write to.

### Crashes and ANRs

After every journey's steps, passed or failed, Journeys reads the phone's events log (read-only) for a crash or
ANR of the app (`app` and `app_packages`) since the journey started. One makes the journey `failed`, with the log
in its failure, even when every step passed. When the log cannot be read, or no longer goes back to the start,
a journey whose steps passed is `unverified`: not a pass, and the run exits 1. For a journey whose steps passed,
the check comes after its `after:` hooks, so a crash during those counts too. After a failed step it checks before and after the hooks.

A helper process the app starts under another package's name (a WebView renderer) writes no crash record of its
own. Journeys learns its name from the events log's `am_proc_start` record (the one that names the app), and a
crash log line that names it (`Process: <helper>,` or `>>> <helper> <<<`) is the app's crash, with the lines of
that process at that time. Not seen: a helper that started before the events log's oldest line, a start record the
log cut, and a helper crash whose lines the phone dropped from the crash log.
When the phone has dropped an app process's lines from the crash log after an `am_crash` or `am_anr`, the stack comes from the
phone's dropbox (`dumpsys dropbox --print`, read-only): only an entry with that process id and process name,
written since the journey started.

## Sets

```yaml
sets:
  smoke: {tags: [smoke]}
  nightly: {journeys: [buy-one, refund]}
  flagged:
    tags: [flag]
    before: [{name: set_flag, args: {flag: new_checkout, enabled: true}}]
    after: [{name: reset_flag, args: {flag: new_checkout}}]
```

`run all` runs every journey.

## Proposals

| Kind | What promote does |
|---|---|
| expect-to-goto | a journey's `expect: S` becomes `goto: S` (the app now opens elsewhere first) |
| edge-to | an edge's `to:` changes (the tap now opens another known screen first) |
| new-edge | appends an edge |
| new-screen | appends a screen (named from its heading, or `--name`) and edges from it |

Promote edits the files in place and re-checks the pack. Review the diff in the pack's git.

## Sync with the team's flow files

A team that keeps Maestro flows in its project can keep them and the journeys as one, with one
source of truth:

```yaml
sync:
  source: journeys      # journeys (default): the journeys are the truth; or framework: the flows are
  dir: ../app/.maestro/journeys   # the team's flow folder, from the pack folder
  format: maestro       # the only format sync knows (the Appium export is one-way)
```

- `source: journeys`: `journeys sync` writes each journey as `<name>.yaml` in `dir`, with a
  `# generated by Journeys` header and a hash of the flow. A developer's own new flow there (no
  header) is imported as a draft; once that draft is promoted, `sync` writes `<name>.yaml` for it and
  deletes the developer's file (whatever its name), if that file did not change since the import.
  When the import left something out (a `runFlow`, a `swipe`: no neutral word), the flow is `lossy`:
  sync keeps it until you carry those parts into the journey and run `journeys sync --accept <file>`.
  When two flows have one name, the top-level one keeps it and one in a subfolder becomes a
  `<folder>-<name>` draft (`login.yaml` is `login`, `auth/login.yaml` is `auth-login`); a name that
  is still taken is reported as `name-taken`. A file that differs from a journey's file only in case (`Open-Display.yaml`) is never
  written over (macOS and Windows folders ignore case): it is `name-taken`, unless it is the flow
  that journey was imported from, which sync replaces like any other (the same holds for
  `<name>.yml`). A flow that another flow runs (`runFlow`) is never deleted: it is `referenced`
  until that flow points at the generated one. A developer flow renamed after its import is a new
  flow to sync: it imports as another draft, and the old record is dropped (or, with
  `source: framework`, reported as `flow-removed`). A draft renamed before it is
  promoted keeps its link to its flow (found by its steps), so no second copy appears.
- `source: framework`: the flows are the truth. `journeys sync` imports each flow as a draft and
  imports it again when the flow changes: the steps come from the flow, tags and other keys added in
  Journeys stay, comments in the journey file do not. A journey whose steps were edited in Journeys
  is reported (`journey-edited`, or `conflict` when the flow changed too), never overwritten.
- `journeys check-sync` lists every difference and exits 1 when there is any: missing, stale,
  hand-edited and orphan flows, unimported, edited, superseded or lossy developer flows, a flow with a
  journey's name, unreadable or invalid files, changed or removed flows, journeys edited in Journeys,
  conflicts and journeys with no flow. `sync` fixes
  what it safely can and lists the rest; it never overwrites a hand edit, and deletes a generated
  flow whose journey is gone only with `--prune`.
- Every `.yaml` and `.yml` file under `dir` is a flow, subfolders too, except Maestro's
  `config.yaml` (never written: a journey named `config` is reported) and files or folders that
  start with a dot.
- With `source: journeys`, to decline a developer's flow, delete the draft it became and run
  `journeys sync --decline <file>`: the flow stays out until it changes. Until then it is reported as
  `unlinked` (a draft renamed and edited before promotion looks the same: delete the old flow then).
  With `source: framework` the flow is the truth: delete the flow to drop it. A flow none of whose commands could be imported is reported (`empty-import`) until its
  draft gets real steps or is deleted. A journey that cannot be written as a flow is reported
  (`unexportable`); a generated flow under another file name is a `duplicate` (`--prune` deletes it,
  as it does orphans, unless it was edited by hand).
- `sync-state.json` in the pack remembers which flow became which journey: commit it with the pack.

## Export

`journeys export maestro NAME [-o flow.yaml]` and `journeys export appium NAME [-o name.e2e.js]` write
one journey (or draft) as the team's own test, to run with its own tool. Without `-o` the test goes to
stdout; `-o` never writes over a file. Each line about a part that could not be exported starts with
`NOTE` on stderr.

The Maestro export (and the maestro driver) also:

- starts each text and id selector with `(?-ims)`. Maestro matches selectors without case, with
  `.` across lines and `^`/`$` at each line by default; the prefix turns that off, so the flow
  matches what the journey matches. Import drops it again, and a flow written without it gets a
  note: Maestro matched its texts and ids without case, the draft matches them with case.
- sends an id as plain text (`a.b` goes as `a\.b`). Maestro reads an id as a pattern and matches it
  against the whole resource-id and against the part after its last `/`. So `{id: name}` goes as the
  name and matches that name in any package; `{id: pkg:id/name}` goes whole and matches only that
  package. Only these two shapes go. Refused: an empty part (`:id/next`), a `/` in a part (`x/y`,
  `p/q:id/next`, `pkg:id/a/b`), and a `${` anywhere (reserved: Maestro would read a variable's value
  as a pattern).
- Two id gaps stay. `{id: pkg:id/name}` does not find a view whose resource-id has no package
  (`name`, `g/name`, `:id/name`; a Compose test tag, for example): the step fails, so write
  `{id: name}` for such a view. `{id: name}` also matches a resource-id whose name holds a `/` and
  ends in `/name` (not a valid Android resource name).
- Import reads an escaped id back as plain text. Left out with a note: an id Maestro reads as another
  pattern (a hand-written `a\.b` or `[` too), and an id that would read as a `${NAME}`. An older
  flow's id with a `.` or a `/` in its name gets a note; a `.` in the package does not (it matched
  any character, nearly always harmless). An imported id in a shape the maestro driver refuses
  (`p/q:id/next`) fails when that step runs on Maestro.
- Every YAML file Journeys writes reads a text with U+0085, U+2028 or U+2029 back unchanged (flows,
  drafts and map proposals quote U+0085; the others write non-ASCII as escapes); a comment line holds no
  line break.
- refuses `press: search` (Maestro has no Search key).
- checks each pattern as Java reads it (the rules and why: "Patterns in Java and JavaScript" below).

What both exports do:

- The whole journey runs at once, as one test. There are no detours, no explore and no proposals:
  those need Journeys.
- `goto` follows the map's path from the last `expect` or `goto` screen. With no such screen, or
  with a `do`, `input` or hook step since then, the start is unknown: the `goto` is left out with a
  note (add an `expect` before it).
  `expect: SCREEN` becomes checks for the screen's `all` rules that have a text or an id.
- Hook steps and `events.check` steps run only in Journeys: they are left out with a note.

Maestro (`appId` + flow): `${NAME}` in a text stays a Maestro variable; run it with
`maestro test -e NAME=...`. An id with `${NAME}` is refused (see above). Maestro runs each `${...}` in a
flow as JavaScript when a `}` comes before the next `$`, and `${NAME}` is the value of `-e NAME`. So the
export writes a typed `${...}` as it is, and any other `${...}` in a typed text (`${http.get(...)}`) also
runs as JavaScript when you run the flow. Plain text in a tap or check cannot carry one, because it is
written as an escaped pattern. Maestro also drops the `\` of `\${...}`: the export doubles that `\`, so a
pattern like `/a\${2}/` or a typed `\${x}` reaches Maestro as written. Two cases differ, and the export
notes them. A `\` right before `${NAME}` makes Maestro type `${NAME}` itself, while Journeys types the
value after the `\`. An account field `${main.user}` is JavaScript in Maestro, not a `-e` variable: use
its env var name (`${APP_USER}`). Maestro also drops the `\` of a `\${...}` inside a `-e` value.
The `maestro` and `speedrun` drivers are different: Journeys has already put in each `${NAME}` value,
so they write a `\` before each `${` that Maestro or Speedrun would run, and it types or matches the
text as written (Speedrun refuses a `${` with no `}` and no `$` after it).

Appium (a WebdriverIO mocha spec):

- It uses only WebdriverIO's globals (`describe`, `it`, `$`, `driver`) and the team's `wdio.conf`
  picks the Appium server and the device.
- It finds elements as the Journeys Appium driver does. It reads the page source and gives each
  element one label: its text, else its content description, else its hint. It leaves out elements
  entirely outside the window, counts an `index` in page order, and taps the centre of the visible
  part with a W3C pointer action. A selector matches the exact label, or the label as a whole-text
  regex. An id matches as in the driver: by its name, and a package on both sides must agree.
- Text patterns run as JavaScript regexes; the export checks each one as JavaScript reads it ("Patterns
  in Java and JavaScript" below). A pattern JavaScript cannot read that the check does not know still
  stops the spec when it loads, before it touches the device.
- Checks and taps wait 5 s for the element; `scroll_to` swipes (a slow drag) for up to 20 s until
  all of the element is on the screen; `wait_idle` waits up to 3 s for the screen to stop changing;
  `launch` (`mobile: terminateApp`, `mobile: activateApp`) waits up to 5 s for the app's elements. The test sets its own mocha timeout from the
  number of steps (mocha's default 60 s is too short for most journeys).
- Keys and `erase` use `mobile: pressKey`; `launch` with `clear_state` uses `mobile: clearApp`;
  `hide_keyboard` uses the old route, else `mobile: hideKeyboard`, and no keyboard up is nothing to
  hide; a keyboard that "cannot be hidden" fails the step. An expired session (WebdriverIO's `invalid session id`) fails the step at once; a page source that cannot be read is read again until
  the wait ends.
- Typed `${NAME}` is read from the environment when the spec runs (an account field from its env
  var), so the value is never in the file. A `${NAME}` in a selector is refused: write the value, or
  run that journey with Journeys.
- A journey where every step is left out is refused ("nothing to export").
- The export is one-way: a spec cannot be imported back, and `sync:` does not write specs.
- Typed values reach the Appium server as element text, so its log and WebdriverIO's (`logLevel`,
  `outputDir` in `wdio.conf`) can hold them, as with the Journeys Appium driver.
- The spec is tested against a pretend WebdriverIO (`tests/wdio_sim.js`), not yet against a real
  WebdriverIO and Appium server. Run it once on your setup before you trust it.

### Patterns in Java and JavaScript

Journeys reads every pattern as Python's `re` does. Maestro (the maestro driver and a Maestro export)
reads it as Java: a Kotlin `Regex` with ignore-case, dot-all and multiline on (Kotlin also turns on
Unicode case), and `(?-ims)` in front. The Appium export reads it as JavaScript (`new RegExp` with no
flags). The two disagree with Python in many corners, so Journeys gives them only a shared subset.

The contract: a pattern in the subset with no note matches the same texts in Python, Java and
JavaScript. A note names a difference that shows only on some texts. Anything outside the subset is
refused, with a hint, even where one engine happens to read it the same: Journeys never sends a pattern
it has not proven. `tests/test_regex_parity.py` checks it on Java 11, 17 and 25 and node 22 and 23: a
table with every rule and each case a review found, and a sampled fuzz of the subset's grammar (about
80,000 pattern and text pairs per engine with `JOURNEYS_FUZZ=20000`, none differing). A fuzz samples:
it is strong evidence, not a proof.

The subset:
- any character, except a lone `\uD800`-`\uDFFF` half, and for JavaScript an emoji (above U+FFFF)
  before a quantifier or inside a `[...]` class (two units there: write `(?:😀){2}`, or `(?:a|b)` for a
  choice);
- an escaped ASCII punctuation mark or space (`\.`, `\$`, `\(`, `\ `, ...), `\t`, `\n`, `\r`, `\f`,
  `\xHH` and `\uHHHH` (not a `\uD800`-`\uDFFF` half);
- `\d`, `\D`, `\w`, `\W`, `\s`, `\S`, `\b` and `\B`, noted: `\d` and `\w` know only ASCII in Java and
  JavaScript; `\s` knows only ASCII spaces in Java, and another set in JavaScript (with `\ufeff`;
  Python has `\x1c`-`\x1f`); `\b` differs on text outside ASCII in JavaScript and every Java (more from Java 19); `\B` matches an empty
  text;
- a `[...]` class, with `^` first, ranges (a `-` first or last is the character itself, and can start
  a range, as in `[--/]`) and the escapes above; no `]` first, no `[` or `&&` inside, no `\b` or digit
  escapes inside; for JavaScript no range across U+D800-U+DFFF (it would match halves of emoji: stop at
  `\ud7ff` and start again at `\ue000`); a `[^...]` class, or one with `\D`, `\W` or `\S` inside, is
  noted for JavaScript (it can match half an emoji); a class with both halves of a pair, such as
  `[\s\S]`, holds every character and gets no `\s`, `\d` or `\w` note;
- `( )`, `(?: )` and `|`;
- `*`, `+`, `?`, `{n}`, `{n,}` and `{n,m}` (digits 0-9, at most 2147483647), and their lazy forms; a
  group with a `|` or an optional part inside (`?`, `*`, `+`, `{n,m}`), repeated without a small limit, is
  noted for Java: it can overflow Java's stack on a text of a few thousand characters (about 2,800 to
  4,000 with the default thread stack, measured on Java 11, 17 and 25). For single characters write a class: `[ab]*`, not `(?:a|b)*`;
- `^` at the start of the pattern or of a top-level branch, and `$` at the end of the pattern or of a
  top-level branch (anywhere else they are refused: a pattern matches the whole text anyway);
- `.`, noted: it does not match `\r`, `\u2028` or `\u2029` there, nor `\x85` in Java, nor a whole emoji
  in JavaScript;
- `[\s\S]*`, with no note (every character, any number, in all three; `[\s\S]` alone is a class);
- `(?i)` at the very start, for Maestro only, when the pattern has only ASCII letters (Java folds
  `ß`, `ı`, `İ` and more another way), noted: `[A-Z]` matches the Kelvin sign and `İ` in Python, not in
  Java. For the Appium export write both cases: `[Ss]ave`.

Outside it, and so refused: more than 100 groups, groups nested more than 10 deep, and a count above
100 on a group (times the counts of the groups inside it, so `(?:(?:ab){10}){10}` passes and
`(?:ab){101}` does not): Java and JavaScript recurse on groups and can overflow their stack, while
counts on single characters cost nothing (`[0-9]{999}` passes); patterns Python cannot read; lookarounds (`(?=`, `(?!`, `(?<=`, `(?<!`),
back-references (`\1`), named groups, comments, conditionals and atomic groups; every other inline flag
(`(?s)`: write `[\s\S]` in place of `.` to cross lines; `(?x)`, `(?i:...)`, `(?-i:...)`); possessive
quantifiers; `\A`, `\Z` and `\z`; octal and named escapes (`\0`, `\101`, `\N{...}`); `\a`, `\v`,
`\U...`; a `{` that is not a count; and `{,n}` and `{,}` (write `{0,n}` and `{0,}`).

A map rule may match part of a text. The exports send each top-level branch of it as
`[\s\S]*(?:branch)[\s\S]*`, so it also matches a text with line breaks. A branch's own leading `^`
(after any opening groups that run once) drops the left `[\s\S]*`, and its trailing `$` (before any
closing groups)
becomes `\n?` (Python's `$` also matches before a final line break): `^Save|^Cancel` and `(Total$)`
export as they search. A `^` or `$` inside a group that also has a `|` or a quantifier, as in `(^a|b)c`
or `(^Save)?Cancel`, stays, and is refused. YAML reads `"\uD83D\uDE00"` as two halves of one character:
selectors and map rules join them into the character when the pack loads. A leading `(?i)` stays at the very start. A rule that does not fit is an export error, never
plain text, and the Appium spec matches it only as a pattern. Map rules never hold `${NAME}`. In a
journey's pattern, `\$\{name\}` is that literal text unless the pack declares `name`. An id is never a pattern: both exports
match it as plain text (the Maestro export keeps its package; see above). The maestro driver runs noted patterns without a note. Write the letters
you mean (`[0-9]`, `[A-Za-z]`) when the app shows other text.

## Secrets

Journeys masks `env:` values (as •••) in the text and JSON it writes to the state folder. Screenshots
are pictures and are not masked: a typed value can show in one. Values shorter than 3 characters (a short PIN) are not
masked either: too many ordinary words contain them. The driver's own
tool keeps its own logs outside that: Maestro under `~/.maestro`, Speedrun under
`<state>/speedrun-home`, Appium in the Appium server's log (and WebdriverIO's, for an exported spec). Those logs can hold a typed value, such as a password. Use test accounts, and
clear or protect those folders on a shared machine.
